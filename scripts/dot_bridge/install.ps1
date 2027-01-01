# SPDX-License-Identifier: 0BSD
# After verification, run with powershell.exe -NoProfile -ExecutionPolicy Bypass -File. Compatible with Windows PowerShell 5.1.
[CmdletBinding()]
param(
    [string]$Source,
    [string]$Ref,
    [string]$Sha256,
    [switch]$DryRun,
    [switch]$Yes,
    [switch]$Uninstall
)
$ErrorActionPreference = 'Stop'
# A native intermediary can pass PowerShell 7's module path to Windows PowerShell 5.1.
if ($PSVersionTable.PSEdition -eq 'Desktop') {
    $inbox = [IO.Path]::Combine($PSHOME, 'Modules')
    $env:PSModulePath = $inbox + [IO.Path]::PathSeparator + $env:PSModulePath
}
function Confirm-BridgeAction([string]$Message) {
    Write-Output $Message
    if (!$Yes) {
        try {
            if ([Console]::IsInputRedirected) {
                Write-Output 'Continue [y/N]'
                $reply = [Console]::ReadLine()
            } else {
                $reply = Read-Host 'Continue [y/N]'
            }
        } catch { exit 3 }
        if ($reply -notmatch '^y(es)?$') { Write-Output 'Declined.'; exit 3 }
    }
}
if ($env:OS -ne 'Windows_NT') { Write-Output 'Use install.sh on POSIX.'; exit 2 }
if ($Sha256) {
    if ($Uninstall -or (!$Ref -and !$Source) -or $Sha256 -notmatch '\A[0-9a-fA-F]{64}\z') {
        throw 'Supply -Source ZIP or -Ref REF with the trusted 64-digit SHA-256 of the release ZIP.'
    }
    $Sha256 = $Sha256.ToLowerInvariant()
}
if (!$Uninstall) {
    if ($Ref) {
        if ($Source -or $Ref -notmatch '^[a-zA-Z0-9._/-]+$') { throw 'Supply one valid Git ref or a local source.' }
        $Source = "https://github.com/Azathothas/ToolKit/archive/$Ref.zip#subdirectory=scripts/dot_bridge"
    } else {
        if (!$Source) { $Source = $PSScriptRoot }
        if (Test-Path -LiteralPath "$Source/scripts/dot_bridge/pyproject.toml") { $Source = "$Source/scripts/dot_bridge" }
        if (!(Test-Path -LiteralPath "$Source/pyproject.toml") -and !(Test-Path -LiteralPath $Source -PathType Leaf)) {
            throw 'Supply -Source PATH or -Ref REF.'
        }
        $Source = (Resolve-Path -LiteralPath $Source).ProviderPath
    }
}
$tools = Join-Path $env:LOCALAPPDATA 'DotBridge\tools'
$privateUv = Join-Path $tools 'uv.exe'
$uv = @($privateUv
    (Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
    (Join-Path $env:USERPROFILE '.local\bin\uv.exe')
    (Join-Path $env:USERPROFILE '.cargo\bin\uv.exe')
) | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) } | Select-Object -First 1
$pin = '0.13.15'
$old = $false
if ($uv) {
    $info = & $uv --version
    if ($LASTEXITCODE -ne 0 -or $info -notmatch '^uv (\d+\.\d+\.\d+)') { Write-Output 'uv probe failed.'; exit 2 }
    $version = [version]$Matches[1]
    $old = $version -lt [version]'0.12.0'
    Write-Output "Detected uv $version"
}
if ($DryRun) {
    if ($Sha256) { Write-Output "Required release ZIP SHA-256: $Sha256" }
    if ($Uninstall) { Write-Output 'Would detach MCP and uninstall dot-bridge.' }
    else { Write-Output "Would install $Source with Python 3.13 and configure agents MCP." }
    if (!$uv -or $old) {
        if ($Uninstall) { Write-Output 'Uninstall needs uv 0.12.0 or newer. Install uv before retrying.'; exit 2 }
        Write-Output "Would provision uv $pin."
        if ($old -and !$Yes) { Write-Output 'The upgrade requires confirmation.' }
        exit 0
    }
} elseif (!$uv -or $old) {
    if ($Uninstall) { Write-Output 'Use uv >= 0.12.0 to uninstall.'; exit 2 }
    if ($old) { Confirm-BridgeAction "Outdated uv. Install private uv $pin?" }
    $cpu = $env:PROCESSOR_ARCHITECTURE
    if ($env:PROCESSOR_ARCHITEW6432) { $cpu = $env:PROCESSOR_ARCHITEW6432 }
    switch ($cpu) {
        'AMD64' {
            $arch = 'x86_64'
            $pinnedSha256 = 'acd56d3aa1f34368c52f7f5d3230abdf3e17f43247c396c0096821f5219b5c6c'
        }
        'ARM64' {
            $arch = 'aarch64'
            $pinnedSha256 = '3992b7145b046670430ef0b7797c6df30072f934c944cc3cd0ef67630eef2055'
        }
        default { Write-Output 'Unsupported CPU.'; exit 2 }
    }
    $stage = Join-Path $tools ([guid]::NewGuid().ToString('N'))
    $archive = Join-Path $stage 'uv.zip'
    $ProgressPreference = 'SilentlyContinue'
    try {
        [void][IO.Directory]::CreateDirectory($stage)
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Write-Output "Fetching pinned uv $pin for $arch"
        Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/astral-sh/uv/releases/download/$pin/uv-$arch-pc-windows-msvc.zip" -OutFile $archive
        if ((Get-FileHash -Algorithm SHA256 -LiteralPath $archive).Hash -ne $pinnedSha256) { throw 'hash mismatch' }
        if ($PSVersionTable.PSEdition -eq 'Desktop') {
            [void][Reflection.Assembly]::Load('System.IO.Compression.FileSystem, Version=4.0.0.0, Culture=neutral, PublicKeyToken=b77a5c561934e089')
        }
        $zip = [IO.Compression.ZipFile]::OpenRead($archive)
        try {
            $exe = Join-Path $stage 'uv.exe'
            [IO.Compression.ZipFileExtensions]::ExtractToFile($zip.GetEntry('uv.exe'), $exe)
        } finally { $zip.Dispose() }
        if ([IO.File]::Exists($privateUv)) { [IO.File]::Replace($exe,$privateUv,(Join-Path $stage 'previous.exe')) }
        else { [IO.File]::Move($exe,$privateUv) }
        $uv = $privateUv
    } catch { Write-Output 'uv download, checksum or extraction failed.'; exit 4 }
    finally {
        foreach ($name in 'uv.zip','uv.exe','previous.exe') { [IO.File]::Delete((Join-Path $stage $name)) }
        if ([IO.Directory]::Exists($stage)) { [IO.Directory]::Delete($stage) }
    }
}
# uv writes UTF-8. PowerShell reads a command with the code page of the console, which damages a path with an umlaut.
function Read-Uv([string]$Arguments) {
    $start = New-Object System.Diagnostics.ProcessStartInfo $uv, $Arguments
    $start.WorkingDirectory = (Get-Location -PSProvider FileSystem).ProviderPath
    $start.UseShellExecute = $false
    $start.RedirectStandardOutput = $true
    $start.StandardOutputEncoding = New-Object System.Text.UTF8Encoding $false
    $process = [Diagnostics.Process]::Start($start)
    $text = $process.StandardOutput.ReadToEnd()
    $process.WaitForExit()
    $global:LASTEXITCODE = $process.ExitCode
    return $text.Trim()
}
function Resolve-BridgeSource {
    if ($Sha256 -or $Ref) {
        $digest = if ($Sha256) { $Sha256 } else { 'resolve' }
        $python = Read-Uv 'python find 3.13'
        if ($LASTEXITCODE -ne 0) {
            & $uv python install 3.13 | Out-Host
            if ($LASTEXITCODE -ne 0) { throw 'Cannot provision Python 3.13. Check uv and retry.' }
            $python = Read-Uv 'python find 3.13'
            if ($LASTEXITCODE -ne 0) { throw 'Cannot find Python 3.13. Check uv and retry.' }
        }
        $cache = Join-Path $env:LOCALAPPDATA 'DotBridge/wheels'
        $OutputEncoding = New-Object System.Text.UTF8Encoding $false
        $name = @'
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
'@ | & $python -IB - $uv $Source $digest $cache $Ref
        if ($LASTEXITCODE -ne 0) { exit 4 }
        return Join-Path $cache $name
    }
    return $Source
}
$bin = Read-Uv 'tool dir --bin'
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$toolDir = Read-Uv 'tool dir'
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$bridge = Join-Path $bin 'dot_bridge.exe'
$script:Receipt = $null
# File.Delete says nothing about a missing file, but fails when its folder is missing too.
function Remove-BridgeFile([string]$Path) {
    if ([IO.Directory]::Exists([IO.Path]::GetDirectoryName($Path))) { [IO.File]::Delete($Path) }
}
# Preserve expandable variables, empty entries, and edits made after installation.
function Get-BridgePathEdit([string]$Current, [string]$Bin, [switch]$Remove) {
    # A quoted entry can contain semicolons. Preserve it as one directory.
    $entries = $Current -split ';(?=(?:[^"]*"[^"]*")*[^"]*$)'
    if ($Remove) {
        $index = [Array]::IndexOf($entries, $Bin)
        if ($index -lt 0) { return $Current }
        $kept = [Collections.Generic.List[string]]::new($entries)
        $kept.RemoveAt($index)
        return ($kept -join ';')
    }
    foreach ($entry in $entries) {
        $expanded = [Environment]::ExpandEnvironmentVariables($entry.Trim().Trim('"')).Replace('/', '\').TrimEnd('\')
        if ($expanded -eq $Bin.TrimEnd('\')) { return $Current }
    }
    if ($Current.Length) { return "$Bin;$Current" }
    return $Bin
}
function Set-BridgeUserPath([switch]$Remove) {
    if ($bin.Contains(';')) {
        if (!$Remove) { Write-Output "Windows PATH separates directories with semicolons. Use the full command path $bridge." }
        return
    }
    $owner = $null
    $key = $null
    try {
        $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment')
        $owner = $key.OpenSubKey('DotBridge', $true)
        if ($Remove -and (!$owner -or $null -eq $owner.GetValue($bin))) { return }
        $raw = $key.GetValue('Path', $null, 'DoNotExpandEnvironmentNames')
        $next = Get-BridgePathEdit $raw $bin -Remove:$Remove
        if ($next -cne [string]$raw) {
            $kind = if ($null -eq $raw) { 'ExpandString' } else { $key.GetValueKind('Path') }
            if ($kind -notin 'String','ExpandString') { throw 'Unsupported user PATH registry type.' }
            if (!$Remove) {
                if (!$owner) { $owner = $key.CreateSubKey('DotBridge') }
                $owner.SetValue($bin, [int]($null -eq $raw))
            }
            if ($Remove -and !$next -and $owner.GetValue($bin) -eq 1) { $key.DeleteValue('Path') }
            else { $key.SetValue('Path', $next, $kind) }
            # Request the user environment broadcast without rewriting PATH or touching an existing variable.
            try {
                $notice = 'DotBridgePathNotice_' + [guid]::NewGuid().ToString('N')
                [Environment]::SetEnvironmentVariable($notice, [NullString]::Value, 'User')
                if ($Remove) { Write-Output "Removed $bin from your user PATH." }
                else { Write-Output "Added $bin to your user PATH. Open a new terminal to use dot_bridge." }
            } catch {
                $reason = $_.Exception.GetBaseException().Message
                Write-Warning -WarningAction Continue "Your user PATH changed, but Windows notification failed: $reason Sign out and back in to refresh it."
            }
        }
        if ($Remove) {
            $owner.DeleteValue($bin)
            if ($owner.ValueCount -eq 0) {
                $owner.Dispose()
                $owner = $null
                $key.DeleteSubKey('DotBridge')
            }
        }
    } catch {
        $reason = $_.Exception.GetBaseException().Message
        throw "Could not finish the user PATH change for $bin. $reason Check your user environment settings and rerun this installer."
    } finally {
        if ($owner) { $owner.Dispose() }
        if ($key) { $key.Dispose() }
    }
}
# uv ignores tool stores with a subfolder that is not a package name.
function Get-BridgeStore {
    $pointer = Join-Path $toolDir '.dot-bridge-store'
    if (Test-Path -LiteralPath $pointer) { return [IO.File]::ReadAllText($pointer).Trim() }
    return $toolDir
}
function Get-BridgeRoot {
    if ($script:AllowPending) {
        $stage = Join-Path (Get-BridgeStore) '.dot-bridge-rollback'
        if ([IO.File]::Exists((Join-Path $stage 'publishing'))) {
            try { $plan = [IO.File]::ReadAllText((Join-Path $stage 'plan.json')) | ConvertFrom-Json }
            catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] { $plan = $null }
            if ($plan.finish -and $plan.new -cmatch '^[0-9a-f]{16}([0-9a-f]{16})?$') {
                return Join-Path (Get-BridgeStore) "$($plan.new)/tools/dot-bridge"
            }
        }
    }
    $pointer = Join-Path $toolDir '.dot-bridge-active'
    if (Test-Path -LiteralPath $pointer) {
        # After uv tool install --force the public command starts uv's own folder, whatever the pointer still says.
        $own = Join-Path $toolDir 'dot-bridge/Scripts/dot_bridge.exe'
        if ((Test-Path -LiteralPath $own) -and (Test-Path -LiteralPath $bridge)) {
            $launchers = $own, $bridge | ForEach-Object { [Convert]::ToBase64String([IO.File]::ReadAllBytes($_)) }
            if ($launchers[0] -ceq $launchers[1]) { return Join-Path $toolDir 'dot-bridge' }
        }
        $generation = [IO.File]::ReadAllText($pointer)
        if ($generation -cnotmatch '^[0-9a-f]{16}([0-9a-f]{16})?$') { throw 'Invalid bootstrap generation.' }
        $folder = Join-Path (Get-BridgeStore) $generation
        if (!(Test-Path -LiteralPath $folder)) { $folder = Join-Path $toolDir ".dot-bridge-install-$generation" }
        return Join-Path $folder 'tools/dot-bridge'
    }
    return Join-Path $toolDir 'dot-bridge'
}
function Assert-BridgeTool {
    $selected = Read-Uv 'tool dir'
    if ($LASTEXITCODE -ne 0 -or $selected -ne $toolDir) { throw 'The uv tool directory changed.' }
    $selectedBin = Read-Uv 'tool dir --bin'
    if ($LASTEXITCODE -ne 0 -or $selectedBin -ne $bin) { throw 'The uv bin directory changed.' }
    $root = Get-BridgeRoot
    if (!(Test-Path -LiteralPath (Join-Path $root 'Lib/site-packages/dot_bridge/__init__.py'))) {
        Write-Output 'reinstall dot_bridge: stop the gateway and close Codex and Claude Code, then run:'
        $from = $Source
        if (!$from) {
            # An uninstall names no version.
            $from = 'https://github.com/Azathothas/ToolKit/archive/TAG.zip#subdirectory=scripts/dot_bridge'
            Write-Output 'TAG is the newest dot-bridge-v tag on https://github.com/Azathothas/ToolKit/releases?q=dot-bridge'
        }
        Write-Output "uv tool install --force --python 3.13 `"$from`""
        exit 5
    }
    $python = Join-Path $root 'Scripts/python.exe'
    $check = 'import sys; from dot_bridge.distribution import verify_tool; print(verify_tool(*sys.argv[1:]))'
    if ($script:AllowPending -and (Test-Path -LiteralPath (Join-Path (Get-BridgeStore) '.dot-bridge-rollback/publishing'))) {
        $check = 'import sys; from _dot_bridge_publication import verified_receipt; print(verified_receipt(*sys.argv[1:]))'
    }
    $current = & $python -IB -c $check $root $bin
    if ($LASTEXITCODE -ne 0 -or !$current -or ($script:Receipt -and $script:Receipt -cne $current)) {
        Write-Output 'Cannot verify the selected uv tool or its receipt changed.'
        exit 5
    }
    $script:Receipt = $current
}
# Windows cannot replace files in use. uv removes half of the tool then and leaves a broken command.
function Assert-BridgeIdle {
    $root = (Get-BridgeRoot).TrimEnd('\') + '\'
    $inUse = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
            Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($root, [StringComparison]::OrdinalIgnoreCase) })
    if ($inUse.Count) {
        Write-Output "dot-bridge is in use (process $(($inUse | ForEach-Object { $_.ProcessId }) -join ', ')). Nothing changed."
        $timers = @($inUse | Where-Object { $_.CommandLine -match 'dot_bridge\.compute_maintenance' } | ForEach-Object { $_.ProcessId })
        if ($timers.Count) {
            Write-Output "Process $($timers -join ', ') is the lease timer. It renews your cloud machines and ends by itself after the last one."
            Write-Output 'List them with dot_bridge compute list. End each one with dot_bridge compute down NAME.'
        }
        Write-Output 'Finish open work, run dot_bridge gateway stop, quit Codex and Claude Code, then run this script again.'
        exit 12
    }
}
function Test-BridgeRollback {
    foreach ($folder in $toolDir, (Get-BridgeStore)) {
        foreach ($name in '.dot-bridge-rollback', '.dot-bridge-rollback.verified') {
            if (Test-Path -LiteralPath (Join-Path $folder $name)) { return $true }
        }
    }
    return $false
}
function Invoke-BridgeReplacement([string]$InstallSource) {
    if ($InstallSource -in '--orphans', '--schedules', '--preview-schedules') {
        $externalPython = Join-Path (Get-BridgeRoot) 'Scripts/python.exe'
    } else {
        $externalPython = Read-Uv 'python find --system 3.13'
    }
    if ($LASTEXITCODE -ne 0) {
        throw 'Run install.ps1 from the release checkout with a managed Python 3.13.'
    }
    # Windows PowerShell 5.1 pipes text to native commands with a byte-order mark by default.
    $OutputEncoding = New-Object System.Text.UTF8Encoding $false
    # Standalone copy of upgrade_install.py, checked by the installer regression.
    @'
# SPDX-License-Identifier: 0BSD
"""Windows bootstrap transaction. Runs with a Python outside the tool being replaced."""

import csv
import filecmp
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import tomllib
import uuid
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

NAMES = {"dot_bridge.exe", "dot-bridge.exe", "cg_profile.exe"}
GENERATION_ID = re.compile(r"[0-9a-f]{16}(?:[0-9a-f]{16})?")
STORE_POINTER = ".dot-bridge-store"
EARLIER = ".dot-bridge-install-"  # Generation folders that earlier installers made in uv's tools folder.


@contextmanager
def install_lock(root):
    # On Windows O_TEMPORARY releases the lock and removes the file even after a crash.
    import msvcrt

    fd = None
    try:
        try:
            fd = os.open(root.parent / ".dot-bridge-update.lock", os.O_CREAT | os.O_RDWR | os.O_TEMPORARY)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except PermissionError as exc:
            text = "Another installer of dot_bridge runs. This one changed nothing. Wait for the other, then run this again."
            raise BlockingIOError(f"{text} ({exc})") from exc
        yield
    finally:
        if fd is not None:
            os.close(fd)


def check_stage(stage, root, bins):
    if stage.resolve() != stage.absolute():
        raise ValueError(f"Refusing linked rollback directory {stage}")
    if not any(stage.iterdir()):
        stage.rmdir()
        return False
    stamp = stage / "owner.json"
    try:
        owner = json.loads(stamp.read_bytes())
        if not isinstance(owner, list) or len(owner) != 2 or not all(isinstance(p, str) for p in owner):
            raise ValueError("Incomplete owner stamp")
    except (FileNotFoundError, ValueError):
        if all(p.name in {"owner.json", "owner.json.tmp"} for p in stage.iterdir()):
            for path in stage.iterdir():
                path.unlink()
            stage.rmdir()
            return False
        raise ValueError(f"Cannot establish ownership of rollback data in {stage}") from None
    if owner != [str(root), str(bins)]:
        raise ValueError(f"Check UV_TOOL_DIR and UV_TOOL_BIN_DIR before recovering {stage}")
    return True


def discard(stage):
    # Keep the owner stamp until all other entries are gone, even if cleanup is interrupted.
    for path in stage.iterdir():
        if path.name == "owner.json":
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    (stage / "owner.json").unlink()
    stage.rmdir()


def recover_legacy(root, bins):
    stage = store(root) / ".dot-bridge-rollback"
    committed = stage.with_suffix(".verified")
    if committed.exists() and check_stage(committed, root, bins):
        discard(committed)
    if not stage.exists() or not check_stage(stage, root, bins):
        return
    saved = stage / "environment"
    manifest = stage / "launchers.json"
    restoring = stage / "restoring"
    if saved.exists() or restoring.exists():
        names = json.loads(manifest.read_text())
        if not set(names) <= NAMES:
            raise ValueError("Invalid rollback launcher receipt")
        restoring.touch()
        if saved.exists():
            if root.exists():
                root.rename(stage / "failed")
            saved.rename(root)
        for name in NAMES:
            target = bins / name
            if name in names:
                backup = stage / name
                if not target.is_file() or not filecmp.cmp(backup, target, shallow=False):
                    shutil.copy2(backup, target, follow_symlinks=False)
            elif (stage / ("absent-" + name)).exists():
                target.unlink(missing_ok=True)
        restoring.unlink()
    discard(stage)


def rename(source, target):
    # This file also runs standalone, so it cannot use fileio.atomic_replace.
    for delay in (0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 3.2, None):
        try:
            source.replace(target)
            return
        except OSError as exc:
            if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)


def atomic_text(path, value):
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as stream:
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())
    rename(tmp, path)


def store(root):
    """The folder of the generations and their transactions.

    uv refuses to list any tool while its tools folder has a subfolder that is not a package name. Only the
    pointer files stay there. Without a pointer the folders of an earlier installer are still in place.
    """
    try:
        path = Path((root.parent / STORE_POINTER).read_text(encoding="utf-8").strip())
    except FileNotFoundError:
        return root.parent
    if not path.is_absolute() or path != path.resolve():
        raise ValueError(f"Invalid installation folder in {root.parent / STORE_POINTER}")
    return path


# Longest native library path in the locked Windows wheels. The build hash has 32 digits.
WINDOWS_LIBRARY = "Lib/site-packages/av.libs/libwinpthread-1-2563ec9690e91111" + "d7b5d9db5f397727.dll"


def check_windows_target(prefix):
    library = prefix / WINDOWS_LIBRARY
    length = len(str(library).encode("utf-16-le")) // 2
    if length >= 252:
        raise ValueError(
            f"The longest Windows library path needs {length} characters (limit 251): {library}. "
            "For a fresh installation, set UV_TOOL_DIR to a shorter path and run install.ps1."
        )


def store_parent(root, data):
    base = Path(data).resolve()
    if base.stat().st_dev != root.parent.stat().st_dev:
        return root.parent.parent / "db"  # A generation can only be renamed on its own volume.
    profile = Path.home().resolve()
    if base == profile / "AppData/Local" and profile.stat().st_dev == base.stat().st_dev:
        # Leave enough room for the next updater's nested release, even with a long profile name.
        return profile / ".db"
    return base / "db"


def transaction_dirs(base, kind):
    prefix = ".dot-bridge-" + kind + "-"
    return (p for p in base.glob(prefix + "*") if GENERATION_ID.fullmatch(p.name[len(prefix) :]) and p.is_dir())


def open_store(root, bins, data, *, installing=False):
    """Select the store once, then move the transactions of an earlier installer into it."""
    folder = store(root)
    if folder == root.parent:
        folder = store_parent(root, data) / uuid.uuid4().hex[:8]
    if installing and os.name == "nt":
        check_windows_target(folder / ("0" * 16) / "tools/dot-bridge")
    if not (root.parent / STORE_POINTER).exists():
        folder.mkdir(parents=True)
        atomic_text(root.parent / STORE_POINTER, str(folder))
    folder.mkdir(parents=True, exist_ok=True)
    stage = root.with_name(".dot-bridge-rollback")
    if (stage / "plan.json").is_file() and check_stage(stage, root, bins):
        plan = json.loads((stage / "plan.json").read_bytes())
        if aside_dir(bins, plan["new"]).is_dir():
            # The public launchers can be mixed. Point their diagnostics to the new place first.
            for prefix in (current(root)[1], generation(root, plan["new"]) / "tools/dot-bridge"):
                install_guard(prefix, root, bins)
            (stage / "publishing").touch()
    for path in (
        stage,
        stage.with_suffix(".verified"),
        *transaction_dirs(root.parent, "retire"),
        *transaction_dirs(root.parent, "discard"),
    ):
        if path.is_dir() and check_stage(path, root, bins):
            rename(path, folder / path.name)


def generation(root, name):
    if not GENERATION_ID.fullmatch(name):
        raise ValueError("Invalid bootstrap generation")
    path = store(root) / name
    earlier = root.with_name(EARLIER + name)
    if not path.exists() and earlier.exists():
        path = earlier
    if path.absolute() != path.resolve():
        raise ValueError(f"Refusing linked generation {path}")
    return path


def uv_replaced(root):
    """After `uv tool install --force` the public command starts uv's own folder, whatever the pointer still says."""
    try:
        rows = tomllib.loads((root / "uv-receipt.toml").read_text(encoding="utf-8"))["tool"]["entrypoints"]
        (public,) = (p for p in (Path(row["install-path"]) for row in rows) if p.name == "dot_bridge.exe")
        return filecmp.cmp(public, root / "Scripts/dot_bridge.exe", shallow=False)
    except (OSError, ValueError, LookupError, TypeError):
        return False


def current(root):
    try:
        name = (root.parent / ".dot-bridge-active").read_text().strip()
    except FileNotFoundError:
        return "", root
    if uv_replaced(root):
        return "", root
    return name, generation(root, name) / "tools/dot-bridge"


def check_handles(folder, *, packages_only=False):
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create.restype = wintypes.HANDLE
    for path in folder.rglob("*"):
        directory = path.is_dir()
        if directory and packages_only:
            continue
        # DELETE access detects package handles opened without FILE_SHARE_DELETE.
        # A write handle additionally detects executable image sections during retirement.
        access = 0x10000 if packages_only or path.suffix.lower() != ".exe" else 0x40000000
        handle = create(str(path), access, 7, None, 3, 0x02000000 if directory else 0, None)
        if handle == wintypes.HANDLE(-1).value:
            code = ctypes.get_last_error()
            if code in (2, 3):
                continue
            raise PermissionError(code, "Close clients using this installation before updating", str(path))
        kernel.CloseHandle(wintypes.HANDLE(handle))


def publish(source, target, timeout=30):
    # Keep the public name continuously bound, including when the destination image
    # is running. Windows FileRenameInfoEx supports POSIX replacement semantics.
    if os.name != "nt":
        os.replace(source, target)
        return
    import ctypes
    from ctypes import wintypes

    class Rename(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", wintypes.WCHAR * 1),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create.restype = wintypes.HANDLE
    handle = create(str(source), 0x10000, 7, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        encoded = str(target).encode("utf-16le")
        size = Rename.FileName.offset + len(encoded)
        buf = ctypes.create_string_buffer(max(ctypes.sizeof(Rename), size + 2))
        info = Rename.from_buffer(buf)
        info.Flags = 3  # FILE_RENAME_FLAG_REPLACE_IF_EXISTS | FILE_RENAME_FLAG_POSIX_SEMANTICS
        info.FileNameLength = len(encoded)
        ctypes.memmove(ctypes.addressof(buf) + Rename.FileName.offset, encoded, len(encoded))
        # uv trampolines can hold their own image without delete sharing. Wait
        # with the original public name still bound while those readers finish.
        deadline = time.monotonic() + timeout
        while not kernel.SetFileInformationByHandle(wintypes.HANDLE(handle), 22, buf, len(buf)):
            code = ctypes.get_last_error()
            if code not in (5, 32) or time.monotonic() >= deadline:
                raise ctypes.WinError(code)
            time.sleep(0.015)
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))


def aside_dir(bins, name):
    path = bins / (".dot-bridge-aside-" + name)
    if path.absolute() != path.resolve():
        raise ValueError(f"Refusing linked launcher backup {path}")
    return path


GRACE_SECONDS = 24 * 60 * 60
RETRY_MESSAGE = "close the programs using dot_bridge, then rerun the installer or dot_bridge update"


def process_users(folder):
    import psutil

    users = []
    for proc in psutil.process_iter(["pid", "exe", "cwd"], ad_value=None):
        for key in ("exe", "cwd"):
            path = proc.info[key]
            if path and Path(path).is_relative_to(folder):
                users.append(proc.pid)
                break
    return users


def folder_busy(folder, inspector):
    """The processes that use this folder. The process 0 means that the list could not be read."""
    try:
        return process_users(folder)
    except ImportError:
        # The standalone installer uses a system interpreter. The selected tool
        # supplies psutil. Keep the environment if inventory cannot be obtained.
        probe = (
            "from dot_bridge.upgrade_install import process_users; import sys; from pathlib import Path; "
            "print(*process_users(Path(sys.argv[1])))"
        )
        done = subprocess.run([inspector, "-IB", "-c", probe, folder], capture_output=True, text=True, timeout=30)
        return [int(pid) for pid in done.stdout.split()] if done.returncode == 0 else [0]


def retirement_due(marker):
    try:
        since = float(marker.read_text())
    except FileNotFoundError:
        atomic_text(marker, str(time.time()))
        return False
    return time.time() - since >= GRACE_SECONDS


def unlink_loaded(path):
    """Delete this name of a library that a running program has loaded through another name. The program keeps it.

    uv links the files of all its environments to its cache. Older versions of Windows refuse the ordinary deletion of
    such a file (error 5, seen on build 20348 and not on 26300), but not the one with POSIX semantics."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    # DELETE access, all sharing, the link itself. A handle without delete sharing still refuses this.
    handle = kernel.CreateFileW(str(path), 0x10000, 7, None, 3, 0x200000, None)
    if handle == wintypes.HANDLE(-1).value:
        return False
    try:
        flags = wintypes.DWORD(3)  # FILE_DISPOSITION_DELETE | FILE_DISPOSITION_POSIX_SEMANTICS
        return bool(kernel.SetFileInformationByHandle(wintypes.HANDLE(handle), 21, ctypes.byref(flags), 4))
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))


def remove_tree(path):
    """Delete a folder that no running program uses. The caller has checked that."""
    while True:
        try:
            return shutil.rmtree(path)
        except PermissionError as exc:
            if getattr(exc, "winerror", None) != 5 or not exc.filename or not unlink_loaded(exc.filename):
                raise


def remove_environment(path, tomb):
    """Preserve a complete tree until Windows has released the last original file."""
    if path.absolute() != path.resolve() or tomb.absolute() != tomb.resolve():
        raise ValueError("Refusing a linked retirement path.")
    if not path.exists() and not tomb.exists():
        return
    archive = tomb / "snapshot.tar"
    deleting = tomb / "deleting"
    if path.exists():
        if tomb.exists():
            remove_tree(tomb)  # Leftovers from a previous, already restored attempt.
        tomb.mkdir()

        # A single backup file can be unlinked atomically. Even an error on
        # the last file of a large environment leaves a complete restore source.
        def validate_link(member):
            if member.issym() or member.islnk():
                try:
                    tarfile.data_filter(member, path)
                except tarfile.FilterError as exc:
                    raise OSError("Cannot safely restore a link in this environment") from exc
            return member

        with archive.open("xb") as stream:
            with tarfile.open(fileobj=stream, mode="w") as backup:
                backup.add(path, arcname=".", filter=validate_link)
            stream.flush()
            os.fsync(stream.fileno())
        path.rename(deleting)
    if archive.is_file():
        try:
            if deleting.exists():
                remove_tree(deleting)
            archive.unlink()
        except OSError:
            restoring = tomb / "restoring"
            restoring.mkdir(exist_ok=True)
            with tarfile.open(archive, "r:") as backup:
                backup.extractall(restoring, filter="data")
            restoring.rename(path)
            raise
    remove_tree(tomb)  # Also finishes a tombstone predating the snapshot format.


def leave_tools(root, name, aside, inspector):
    """Move an unused generation of an earlier installer out of uv's tools folder. Return its current place."""
    folder = generation(root, name)
    if folder.parent == root.parent != store(root):
        # Windows can rename a folder below a running program, which then cannot import its remaining modules.
        # The two small folders with the launchers answer most of the time without a list of all processes.
        check_handles(aside)
        check_handles(folder / "tools/dot-bridge/Scripts")
        if folder_busy(folder, inspector):
            return folder
        check_handles(folder)
        rename(folder, store(root) / name)
        folder = store(root) / name
    return folder


def retire(root, bins, *, uninstall=False):
    """Remove what updates left behind. Returns (reason, processes, file) for each version that stays."""
    kept = []
    base = store(root)
    if base != root.parent:
        # Removals that an earlier installer could not finish. They hold no working installation.
        for pattern in (EARLIER + "*.retired-*", "dot-bridge.retired-*"):
            for tomb in root.parent.glob(pattern):
                original, _, transaction = tomb.name.removeprefix(EARLIER).partition(".retired-")
                if not GENERATION_ID.fullmatch(transaction) or not (
                    original == root.name or GENERATION_ID.fullmatch(original)
                ):
                    continue
                try:
                    tomb.rename(base / tomb.name.removeprefix(EARLIER))
                except OSError:
                    pass
    for done in transaction_dirs(base, "discard"):
        if check_stage(done, root, bins):
            discard(done)
    stages = list(transaction_dirs(base, "retire"))
    for stage in stages:
        if not check_stage(stage, root, bins):
            continue
        plan = json.loads((stage / "plan.json").read_bytes())
        generation(root, plan["new"])
        aside = aside_dir(bins, plan["new"])
        if abandoned := resolve_preparation(root, bins, stage, plan["new"]):
            stages.append(abandoned)
        # A released guard may have moved the whole journal into retirement.
        for ancestor in plan.get("superseded", []):
            generation(root, ancestor)
            receipt = stage / (".dot-bridge-retire-" + ancestor)
            if receipt.exists():
                promoted = stage.parent / receipt.name
                rename(receipt, promoted)
                stages.append(promoted)
        obsolete = plan["old"] if (stage / "committed").exists() else plan["new"]
        if current(root)[0] == obsolete:
            raise ValueError("Refusing to retire the current installation.")
        inspector = current(root)[1] / "Scripts/python.exe"
        try:
            folder = leave_tools(root, obsolete, aside, inspector) if obsolete else root
            if not uninstall and not retirement_due(stage / "inactive-since"):
                end = float((stage / "inactive-since").read_text()) + GRACE_SECONDS
                end = time.strftime("%Y-%m-%d %H:%M", time.localtime(end))
                kept.append((f"The previous version stays until {end} for programs that still use it.", [], None))
                continue
            if folder.exists() and (users := folder_busy(folder, inspector)):
                kept.append((f"A running program uses the previous version in {folder}.", users, None))
                continue
            check_handles(aside)
            check_handles(folder)
            # Rename first. If Windows denies it, nothing inside has been removed.
            for path, place in ((aside, bins), (folder, base)):
                tomb = place / (path.name + ".retired-" + plan["new"])
                if tomb.exists() and folder_busy(tomb, inspector):
                    raise BlockingIOError(f"Retired directory still in use: {tomb}")
                remove_environment(path, tomb)
        except (OSError, subprocess.TimeoutExpired) as exc:
            file = getattr(exc, "filename", None)
            why = f"{exc.strerror or exc} {file or ''}".strip() if isinstance(exc, OSError) else "a check did not end"
            kept.append((f"The previous version could not be removed: {why}.", [], file))
            continue
        # Removing the plan is the last operation before deleting the receipt.
        done = base / (".dot-bridge-discard-" + plan["new"])
        rename(stage, done)
        discard(done)
    return kept


def retire_orphans(root, bins, data):
    """Collect detached stores after uv removed both pointers with its last tool. Caller holds the install lock."""
    selected = store(root)
    if selected == root.parent and (root.parent / ".dot-bridge-active").exists():
        return
    owner = [str(root), str(bins)]
    guard_end = f"__import__('pathlib').Path({str(root)!r}), __import__('pathlib').Path({str(bins)!r}))"
    active_name, active_prefix = current(root)
    inspector = active_prefix / "Scripts/python.exe"
    parents = {store_parent(root, data)}
    for base in {Path(data).resolve(), root.parent.parent}:
        parents.update((base / "db", base / "DotBridge/installs"))
    for parent in parents:
        for folder in parent.glob("????????"):
            if folder == selected or folder != folder.resolve() or not re.fullmatch("[0-9a-f]{8}", folder.name):
                continue
            if not folder.is_dir() or any(folder.glob(".dot-bridge-rollback*")):
                continue  # A pending transaction can still own public launchers.
            names = {entry.name.removesuffix(".orphan") for entry in folder.glob("*")}
            for name in names:
                generation_dir = folder / name
                if (
                    name == active_name
                    or not GENERATION_ID.fullmatch(name)
                    or generation_dir != generation_dir.resolve()
                ):
                    continue
                hook = generation_dir / "tools/dot-bridge/Lib/site-packages/_dot_bridge_publication.pth"
                stage = folder / (".dot-bridge-retire-" + generation_dir.name)
                stamp = stage / "owner.json"
                try:
                    record = folder / (name + ".orphan")
                    if record.is_file():
                        if record != record.resolve() or json.loads(record.read_bytes()) != owner:
                            continue
                    elif stamp.is_file():
                        if stamp != stamp.resolve() or json.loads(stamp.read_bytes()) != owner:
                            continue
                    elif (
                        hook != hook.resolve()
                        or not hook.is_file()
                        or not hook.read_text(encoding="utf-8").rstrip().endswith(guard_end)
                    ):
                        continue
                    if folder_busy(generation_dir, inspector):
                        continue
                    check_handles(generation_dir)
                    aside = aside_dir(bins, generation_dir.name)
                    check_handles(aside)
                    atomic_text(record, json.dumps(owner))
                    remove_environment(aside, aside.with_name(aside.name + ".retired-" + name))
                    remove_environment(generation_dir, folder / (generation_dir.name + ".retired"))
                    if stage.exists() and check_stage(stage, root, bins):
                        discard(stage)
                    record.unlink()
                except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                    print(f"The previous installation in {generation_dir} stays ({exc}). Run the installer again.")


def adopt(root, bins):
    """Go on from uv's own folder after a direct uv installation, and let the generations before it retire."""
    pointer = root.parent / ".dot-bridge-active"
    if not pointer.exists() or current(root)[0]:
        return
    base = store(root)
    for stage in transaction_dirs(base, "retire"):
        if check_stage(stage, root, bins) and not json.loads((stage / "plan.json").read_bytes())["old"]:
            # It waits to delete uv's own folder, which holds the new installation. Its generation goes instead.
            (stage / "committed").unlink(missing_ok=True)
    name = uuid.uuid4().hex
    draft = base / (".dot-bridge-adopt-" + name)
    draft.mkdir()
    atomic_text(draft / "owner.json", json.dumps([str(root), str(bins)]))
    atomic_text(draft / "plan.json", json.dumps({"old": pointer.read_text().strip(), "new": name}))
    atomic_text(draft / "inactive-since", str(time.time()))
    (draft / "committed").touch()
    rename(draft, base / (".dot-bridge-retire-" + name))
    pointer.unlink()


def owner_counts(pids):
    """The applications that started the held launchers, each process once. No window title or command line is read.

    A launcher and its own Python hold the same file, and one application can start several servers."""
    if not pids:
        return {}
    launchers = NAMES | {name.removesuffix(".exe") for name in NAMES}
    apps = {}
    try:
        import psutil
    except ImportError:
        # The standalone installer's interpreter need not have psutil.
        command = (
            "[Console]::OutputEncoding = New-Object Text.UTF8Encoding $false; "
            "Get-CimInstance Win32_Process -Property ProcessId,ParentProcessId,Name | "
            "Select-Object ProcessId,ParentProcessId,Name | ConvertTo-Csv -NoTypeInformation"
        )
        try:
            listed = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                check=True,
                timeout=8,
            )
            rows = {row["ProcessId"]: row for row in csv.DictReader(listed.stdout.splitlines())}
            for pid in set(pids):
                key = str(pid)
                seen = set()
                while key in rows and key not in seen:
                    seen.add(key)
                    name = rows[key]["Name"]
                    if name.lower() not in launchers and not name.lower().startswith("python"):
                        apps[key] = name
                        break
                    key = rows[key]["ParentProcessId"]
        except (OSError, KeyError, subprocess.SubprocessError):
            pass
        return dict(sorted(Counter(apps.values()).items()))
    try:
        own = {proc.pid for proc in [psutil.Process(), *psutil.Process().parents()]}
    except psutil.Error:
        return {}
    for pid in set(pids) - own:
        try:
            process = psutil.Process(pid)
            if any(parent.pid in own and parent.name().lower() in launchers for parent in process.parents()):
                continue
            while process and (process.name().lower() in launchers or process.name().lower().startswith("python")):
                process = process.parent()
            if process:
                apps[process.pid] = process.name()
        except psutil.Error:
            continue
    return dict(sorted(Counter(apps.values()).items()))


def owner_names(pids):
    return list(owner_counts(pids))


def holders(target):
    if os.name != "nt":
        return []
    # Restart Manager can also identify a process with an ordinary file handle.
    import ctypes
    from ctypes import wintypes

    class UniqueProcess(ctypes.Structure):
        _fields_ = [("pid", wintypes.DWORD), ("started", wintypes.FILETIME)]

    class ProcessInfo(ctypes.Structure):
        _fields_ = [
            ("process", UniqueProcess),
            ("app", wintypes.WCHAR * 256),
            ("service", wintypes.WCHAR * 64),
            ("type", wintypes.DWORD),
            ("status", wintypes.DWORD),
            ("session", wintypes.DWORD),
            ("restartable", wintypes.BOOL),
        ]

    found = set()
    rm = ctypes.WinDLL("rstrtmgr")
    session = wintypes.DWORD()
    if rm.RmStartSession(ctypes.byref(session), 0, ctypes.create_unicode_buffer(33)) == 0:
        try:
            resources = (wintypes.LPCWSTR * 1)(str(target))
            if rm.RmRegisterResources(session, 1, resources, 0, None, 0, None) == 0:
                needed, count, reason = wintypes.UINT(), wintypes.UINT(), wintypes.DWORD()
                rows = None
                for _ in range(3):
                    rc = rm.RmGetList(session, ctypes.byref(needed), ctypes.byref(count), rows, ctypes.byref(reason))
                    if rc == 0 and rows is not None:
                        found.update(row.process.pid for row in rows[: count.value])
                    if rc != 234:  # ERROR_MORE_DATA
                        break
                    count.value = needed.value
                    rows = (ProcessInfo * count.value)()
        finally:
            rm.RmEndSession(session)
    # Include the long-lived uv trampoline itself for each public alias.
    cmd = (
        "$image = [Console]::ReadLine() | ConvertFrom-Json; Get-CimInstance Win32_Process -Property ExecutablePath,ProcessId | "
        "Where-Object { $_.ExecutablePath -eq $image } | ForEach-Object { $_.ProcessId }"
    )
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", cmd],
            input=json.dumps(str(target)) + "\n",  # ASCII, for each code page
            capture_output=True,
            text=True,
            timeout=8,
        )
        found.update(int(pid) for pid in result.stdout.split() if pid.isdecimal())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return sorted(found)


class PublicationDeferred(OSError):
    def __init__(self, blocked, *, automatic=False, refresh_from=None):
        self.blocked = blocked
        self.selected = False
        names = owner_names({pid for pids in blocked.values() for pid in pids})
        if not names and refresh_from is not None:
            # A pending record can outlive the processes that first held the launchers.
            names = owner_names({pid for name in blocked if name in NAMES for pid in holders(refresh_from / name)})
        windows = ", ".join(sorted(blocked)) or "dot_bridge"
        self.message = f"Waiting to replace {windows}" if automatic else f"Close the windows running {windows}"
        if names:
            self.message += f" in {', '.join(names)}"
        self.message += (
            ". Updates can continue. Publication will resume automatically."
            if automatic
            else f". Then {RETRY_MESSAGE}."
        )
        self.record = json.dumps(dict(status="publication_deferred", message=self.message, blocked=blocked))
        super().__init__(json.dumps(dict(status="publication_deferred", message=self.message, blocked=sorted(blocked))))


def resume_publication(root, bins, name):
    """Retry outside the public launcher: on Windows that launcher may itself hold the last image."""
    folder = generation(root, name)
    try:
        with install_lock(folder / "retry"):
            delay = 1
            while True:
                try:
                    with install_lock(root):
                        stage = store(root) / ".dot-bridge-rollback"
                        try:
                            plan = json.loads((stage / "plan.json").read_bytes())
                        except FileNotFoundError:
                            return
                        if plan["new"] != name or not plan.get("finish") or not (stage / "publishing").exists():
                            return
                        recover(root, bins, immediate=True)
                        return
                except (BlockingIOError, PublicationDeferred):
                    time.sleep(delay)
                    delay = min(30, delay * 2)
    except BlockingIOError:
        return  # Another copy already watches this generation.


def start_detached(argv, cwd):
    options = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=cwd)
    if os.name != "nt":
        return subprocess.Popen(argv, start_new_session=True, **options)
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        return subprocess.Popen(argv, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 5:
            raise
        return subprocess.Popen(argv, creationflags=flags, **options)


def start_publication_retry(root, bins, name):
    if os.name == "nt":
        helper = generation(root, name) / "tools/dot-bridge/Lib/site-packages/_dot_bridge_publication.py"
        start_detached([sys._base_executable, "-IB", helper, "--finish", root, bins, name], root.parent)


def publication_guard(anchor, bins):
    # Called by a .pth file for public uv scripts only, including versions
    # published before the selection protocol existed. site may run it twice.
    import dot_bridge.__main__ as entry

    def launch():
        stage = store(anchor) / ".dot-bridge-rollback"
        exe = Path(sys.argv[0]).with_suffix(".exe").name
        args = sys.argv[1:]
        help_requested = "--help" in args or "-h" in args
        preview = help_requested or "--dry-run" in args
        updating = args[:1] == ["update"] and exe != "cg_profile.exe"
        plan = {}
        mixed = False
        deferred = False
        try:
            if not preview:
                try:
                    with install_lock(anchor):
                        recover(anchor, bins, immediate=True)
                except PublicationDeferred:
                    deferred = True
                except OSError:
                    pass
            # Recovery may have finished or superseded the plan seen when the .pth hook fired.
            plan = json.loads((stage / "plan.json").read_bytes())
            pending = (stage / "pending.json").exists()
            if plan.get("finish"):
                if deferred:
                    start_publication_retry(anchor, bins, plan["new"])
            else:
                aside = aside_dir(bins, plan["new"])
                changed = []
                for name in NAMES:
                    target, backup = bins / name, aside / name
                    replaced = backup.exists() and (not target.exists() or not target.samefile(backup))
                    added = (aside / ("absent-" + name)).exists() and target.exists()
                    if replaced or added:
                        changed.append(name)
                mixed = bool(changed) and (len(changed) < len(NAMES) or current(anchor)[0] != plan["new"])
        except FileNotFoundError:
            pending = False
        message = "Launcher replacement is in progress." if plan.get("finish") else RETRY_MESSAGE
        # The updater reports live owners for previews. Saved process IDs may already belong to other apps.
        report_preview = updating and preview and plan.get("finish")
        if (
            pending
            and not help_requested
            and not report_preview
            and (not plan.get("finish") or updating or args[:1] == ["version"])
        ):
            if blocked := pending_holders(stage):
                message = PublicationDeferred(
                    blocked, automatic=plan.get("finish"), refresh_from=bins if updating else None
                ).message
        if plan.get("finish") and (stage / "publishing").exists():
            # Every public name uses the same verified candidate while any images are held.
            selected = generation(anchor, plan["new"]) / "tools/dot-bridge"
            command = [selected / "Scripts" / exe, *args]
            if args[:1] == ["version"] and "--json" in args:
                result = subprocess.run(command, stdout=subprocess.PIPE, encoding="utf-8")
                if not result.returncode:
                    print(
                        json.dumps(
                            dict(
                                json.loads(result.stdout),
                                publication_state="publication_deferred",
                                publication_message=message,
                            )
                        )
                    )
                return result.returncode
            if updating and pending and not help_requested and not report_preview:
                print(message, file=sys.stderr)
            return subprocess.call(command)
        command = [current(anchor)[1] / "Scripts" / exe, *args]
        if plan.get("finish") or help_requested:
            return subprocess.call(command)  # Recovery finished while this public launcher was starting.
        if pending or mixed:
            state = "mixed" if mixed else "publication_deferred"
            print(f"dot_bridge: {state}: {message}", file=sys.stderr)
            if args[:1] == ["version"] and exe != "cg_profile.exe":
                result = subprocess.run(command, capture_output=True, text=True)
                if result.returncode:
                    sys.stderr.write(result.stderr)
                elif "--json" in args:
                    print(
                        json.dumps(
                            dict(json.loads(result.stdout), publication_state=state, publication_message=message)
                        )
                    )
                else:
                    print(f"{result.stdout.rstrip()} [{state}]")
                return result.returncode
            if updating and pending and not preview:
                deferred = (stage / "pending.json").exists()
                print(
                    json.dumps(
                        dict(
                            status="publication_deferred" if deferred else "rolled_back",
                            message=message if deferred else "Previous launchers restored.",
                        )
                    )
                )
                return int(deferred)
        return subprocess.call(command)

    entry.run = entry.cg_profile = launch


def install_guard(prefix, anchor, bins):
    site = prefix / "Lib/site-packages"
    source = globals().get("STANDALONE_SOURCE")
    if source is None:
        source = Path(__file__).read_text(encoding="utf-8")
    atomic_text(site / "_dot_bridge_publication.py", source)
    # Scope the hook to these three exact public paths. Private launchers and
    # unrelated Python processes retain their normal startup behavior.
    # Compare resolved paths so a junction or symlink to the public bin directory is the same launcher.
    paths = tuple(os.path.normcase(os.path.realpath(str(bins / name))) for name in sorted(NAMES))
    marker = str(store(anchor) / ".dot-bridge-rollback" / "publishing")
    hook = (
        f"import os, sys; sys.argv and os.path.normcase(os.path.realpath(sys.argv[0])) in {paths!r} and "
        f"os.path.isfile({marker!r}) and "
        f"__import__('_dot_bridge_publication').publication_guard("
        f"__import__('pathlib').Path({str(anchor)!r}), __import__('pathlib').Path({str(bins)!r}))\n"
    )
    atomic_text(site / "_dot_bridge_publication.pth", hook)


def replacement_stage(prefix):
    if len(prefix.parents) > 2 and prefix.parent.name == "tools":
        directory = prefix.parents[1]
        if GENERATION_ID.fullmatch(directory.name):
            return directory.parent / ".dot-bridge-rollback"
        if directory.name.startswith(EARLIER) and GENERATION_ID.fullmatch(directory.name[len(EARLIER) :]):
            prefix = directory.parent / "dot-bridge"
    return store(prefix) / ".dot-bridge-rollback"


def publishing_build(prefix):
    stage = replacement_stage(prefix)
    if not (stage / "publishing").is_file():
        return None
    try:
        plan = json.loads((stage / "plan.json").read_bytes())
        root = Path(json.loads((stage / "owner.json").read_bytes())[0])
    except FileNotFoundError:
        return None  # Completion moved the transaction into retirement.
    if plan.get("finish") and store(root) == stage.parent:
        target = generation(root, plan["new"]) / "tools/dot-bridge"
        if prefix in (root, target):
            return target
        for name in [plan["old"], *plan.get("superseded", ())]:
            participant = generation(root, name) / "tools/dot-bridge" if name else root
            if prefix == participant:
                return target
    return None


def pending_launcher(prefix, target, local):
    """Only a public hard link saved by this candidate's unfinished publication may still be old."""
    if len(prefix.parents) < 3 or prefix.parent.name != "tools":
        return False
    stage = replacement_stage(prefix)
    if not (stage / "publishing").is_file():
        return False
    root, bins = map(Path, json.loads((stage / "owner.json").read_bytes()))
    plan = json.loads((stage / "plan.json").read_bytes())
    name = plan["new"]
    if not plan.get("finish") or target.parent != bins or generation(root, name) / "tools/dot-bridge" != prefix:
        return False
    aside = aside_dir(bins, name)
    staged = aside / ("new-" + target.name)
    return (
        (aside / target.name).is_file()
        and target.samefile(aside / target.name)
        and not staged.is_symlink()
        and filecmp.cmp(staged, local, shallow=False)
    )


def verify_pending_install(root, bins, stage):
    # The published 0.2.2 verifier only accepts a uniform bin directory. Check each alias
    # against its own receipt, including the saved hard link for a still-running image.
    check_stage(stage, root, bins)
    plan = json.loads((stage / "plan.json").read_bytes())
    if not plan.get("finish") or not (stage / "publishing").is_file():
        raise ValueError("Launcher rollback is incomplete. Run the installer again after the listed programs exit.")
    prefix = generation(root, plan["new"]) / "tools/dot-bridge"
    receipt = prefix / "uv-receipt.toml"
    entries = tomllib.loads(receipt.read_text(encoding="utf-8"))["tool"]["entrypoints"]
    targets = [Path(entry["install-path"]) for entry in entries]
    if receipt.is_symlink() or sorted(targets) != sorted(bins / name for name in NAMES):
        raise ValueError("The candidate receipt changed. Inspect its launcher paths before retrying.")
    for target in targets:
        local = prefix / "Scripts" / target.name
        if target.is_symlink() or not (
            filecmp.cmp(target, local, shallow=False) or pending_launcher(prefix, target, local)
        ):
            raise ValueError(f"Public launcher {target} changed. Inspect it before retrying the update.")
    return prefix


def verified_receipt(prefix, bin_dir):
    """Check a held release using the bootstrap that installed its publication guard."""
    import hashlib
    from dot_bridge.distribution import verify_tool

    prefix, bins = Path(prefix), Path(bin_dir)
    if prefix != Path(sys.prefix):
        raise ValueError("The selected Python and tool directory differ. Check the installation and retry.")
    stage = replacement_stage(prefix)
    try:
        if (stage / "publishing").is_file():
            root = Path(json.loads((stage / "owner.json").read_bytes())[0])
            if verify_pending_install(root, bins, stage) != prefix:
                raise ValueError("The selected installation changed. Retry the installer.")
            return hashlib.sha256((prefix / "uv-receipt.toml").read_bytes()).hexdigest()
    except FileNotFoundError:
        if stage.exists():
            raise
    return verify_tool(str(prefix), str(bins))


def pending_holders(stage, read=Path.read_bytes):
    """The holder snapshot is advisory. Publication verifies the files again on each attempt."""
    try:
        blocked = json.loads(read(stage / "pending.json"))["blocked"]
    except (FileNotFoundError, ValueError, TypeError, KeyError):
        return None
    if not isinstance(blocked, dict) or not blocked or blocked.keys() - NAMES:
        return None
    if not all(
        isinstance(pids, list) and all(type(pid) is int and pid > 0 for pid in pids) for pids in blocked.values()
    ):
        return None
    return blocked


def finish_publication(root, bins, stage, plan):
    aside = aside_dir(bins, plan["new"])
    previous = pending_holders(stage) or {}
    blocked = {}
    private = generation(root, plan["new"]) / "bin"
    for name in sorted(NAMES):
        source, target = aside / ("new-" + name), bins / name
        backup, verified = aside / name, private / name
        if target.is_symlink():
            raise ValueError(f"Public launcher {target} changed. Inspect it before retrying the update.")
        if target.exists() and not (backup.is_file() and target.samefile(backup)):
            if filecmp.cmp(target, verified, shallow=False):
                continue  # An earlier atomic rename published this exact executable.
            raise ValueError(f"Public launcher {target} changed. Inspect it before retrying the update.")
        if not source.is_file() or not filecmp.cmp(source, verified, shallow=False):
            # A missing staged file alone cannot prove the public name was switched.
            tmp = aside / ("retry-" + name)
            shutil.copy2(verified, tmp)
            rename(tmp, source)
        try:
            publish(source, target, timeout=0)
        except PermissionError:
            blocked[name] = previous[name] if name in previous else holders(target)
    if blocked:
        error = PublicationDeferred(blocked, automatic=True)
        if blocked != previous:
            atomic_text(stage / "pending.json", error.record)
        raise error
    atomic_text(root.parent / ".dot-bridge-active", plan["new"])
    (stage / "committed").touch()


def resolve_preparation(root, bins, stage, selected):
    # This receipt is durable before uv starts. An unselected candidate follows ordinary retirement.
    draft = stage / "preparing"
    if not draft.exists() or not check_stage(draft, root, bins):
        return
    if (draft / "plan.json").exists():
        name = json.loads((draft / "plan.json").read_bytes())["new"]
        generation(root, name)
        if selected != name:
            abandoned = store(root) / (".dot-bridge-retire-" + name)
            rename(draft, abandoned)
            return abandoned
    discard(draft)


def recover(root, bins, immediate=False):
    stage = store(root) / ".dot-bridge-rollback"
    if not stage.exists() or not (stage / "plan.json").exists():
        recover_legacy(root, bins)
        return
    check_stage(stage, root, bins)
    plan = json.loads((stage / "plan.json").read_bytes())
    generation(root, plan["new"])
    if plan["old"]:
        generation(root, plan["old"])
    aside = aside_dir(bins, plan["new"])
    if plan.get("finish") and (stage / "publishing").exists():
        resolve_preparation(root, bins, stage, plan["new"])
        finish_publication(root, bins, stage, plan)
        for ancestor in plan.get("superseded", []):
            generation(root, ancestor)
            receipt = stage / (".dot-bridge-retire-" + ancestor)
            if receipt.exists():
                rename(receipt, stage.parent / receipt.name)
    elif current(root)[0] == plan["new"]:
        (stage / "committed").touch()
    else:
        pending_file = stage / "pending.json"
        blocked = pending_holders(stage) or {}
        remaining = {}
        for name in sorted(NAMES):
            backup = aside / name
            target = bins / name
            if backup.exists() and (not target.exists() or not os.path.samefile(backup, target)):
                candidate_link = aside / ("candidate-" + name)
                if target.exists() and not candidate_link.exists():
                    os.link(target, candidate_link)
                try:
                    if immediate:
                        publish(backup, target, timeout=0)
                    else:
                        publish(backup, target)
                except PermissionError:
                    remaining[name] = blocked[name] if immediate and name in blocked else holders(target)
            elif (aside / ("absent-" + name)).exists():
                try:
                    target.unlink(missing_ok=True)
                except PermissionError:
                    remaining[name] = blocked[name] if immediate and name in blocked else holders(target)
        if remaining:
            blocked.update(remaining)
            error = PublicationDeferred(blocked)
            atomic_text(pending_file, error.record)
            raise error
    atomic_text(stage / "inactive-since", str(time.time()))
    rename(stage, stage.with_name(".dot-bridge-retire-" + plan["new"]))


def replace(root, bins, install, verify, *, finish=False, adopt_uv=False, expected=None):
    stage = store(root) / ".dot-bridge-rollback"
    prior = None
    try:
        recover(root, bins)
    except PublicationDeferred:
        prior = json.loads((stage / "plan.json").read_bytes())
        if not finish or not prior.get("finish") or not (stage / "publishing").is_file():
            raise
    if prior:
        old = prior["new"]
        active = verify_pending_install(root, bins, stage)
    else:
        if adopt_uv:
            adopt(root, bins)
        old, active = current(root)
    if expected is not None and active != expected:
        raise ValueError("The first installation changed during the update.")
    retire(root, bins)
    if active.absolute() != active.resolve():
        raise ValueError(f"Refusing linked tool environment {active}")
    receipt = tomllib.loads((active / "uv-receipt.toml").read_text(encoding="utf-8"))
    paths = [Path(row["install-path"]) for row in receipt["tool"]["entrypoints"]]
    if not paths or any(p.parent != bins or p.name not in NAMES for p in paths):
        raise ValueError("Cannot verify the uv receipt's launcher paths.")
    if not finish:
        check_handles(active / "Lib", packages_only=True)
    while True:
        name = uuid.uuid4().hex[:16]
        folder = generation(root, name)
        if (
            not folder.exists()
            and not aside_dir(bins, name).exists()
            and not (store(root) / (".dot-bridge-retire-" + name)).exists()
        ):
            break
    candidate = folder / "tools/dot-bridge"
    private_bin = folder / "bin"
    aside = aside_dir(bins, name)
    if os.name == "nt":
        check_windows_target(candidate)
    draft = stage / "preparing" if prior else stage
    draft.mkdir()
    atomic_text(draft / "owner.json", json.dumps([str(root), str(bins)]))
    switching = False
    try:
        plan = {"old": old, "new": name, **({"finish": True} if finish else {})}
        atomic_text(draft / "plan.json", json.dumps(plan))
        folder.mkdir()
        install(candidate, private_bin)
        verify(candidate, private_bin)
        aside.mkdir()
        for entry in sorted(NAMES):
            target = bins / entry
            if target in paths:
                os.link(target, aside / entry)
            elif target.exists():
                raise ValueError(f"Refusing to replace unowned launcher {target}")
            else:
                (aside / ("absent-" + entry)).touch()
            shutil.copy2(private_bin / entry, aside / ("new-" + entry))
        if prior:
            # The old guard reads plan.json on every public launch. Switch it only after every
            # alias, including images belonging to older generations, can dispatch the verified candidate.
            ancestors = [*prior.get("superseded", []), old]
            for previous in [prior["old"], *ancestors]:
                prefix = generation(root, previous) / "tools/dot-bridge" if previous else root
                install_guard(prefix, root, bins)
            history = stage / (".dot-bridge-retire-" + old)
            history.mkdir(exist_ok=True)
            atomic_text(history / "owner.json", json.dumps([str(root), str(bins)]))
            atomic_text(history / "plan.json", json.dumps({"old": prior["old"], "new": old}))
            (history / "committed").touch()
            atomic_text(history / "inactive-since", str(time.time()))
            atomic_text(stage / "plan.json", json.dumps(dict(plan, superseded=ancestors)))
        else:
            (stage / "publishing").touch()
        switching = True
        if finish:
            return  # The finally block publishes this generation and records any outstanding launchers.
        for entry in sorted(NAMES):
            try:
                publish(aside / ("new-" + entry), bins / entry)
            except PermissionError as exc:
                error = PublicationDeferred({entry: holders(bins / entry)})
                atomic_text(stage / "pending.json", error.record)
                raise error from exc
        atomic_text(root.parent / ".dot-bridge-active", name)
    finally:
        try:
            recover(root, bins)
        except PublicationDeferred as exc:
            if switching and finish:
                exc.selected = True
            if finish:
                start_publication_retry(root, bins, name if switching or not prior else old)
            if not prior or switching:
                raise


def install_candidate(uv, source, candidate, private_bin, *, environment=None):
    if os.name == "posix":
        from . import posix_install

        return posix_install.install_candidate(uv, source, candidate, private_bin, environment=environment)
    destinations = {"UV_TOOL_DIR": str(candidate.parent), "UV_TOOL_BIN_DIR": str(private_bin)}
    # uv should never recommend adding a staging directory to the user's PATH.
    destinations["PATH"] = os.pathsep.join(os.get_exec_path(environment)) + os.pathsep + str(private_bin)
    if environment is None:
        # The published installer runs this module alone under a dedicated system interpreter.
        for key, value in destinations.items():
            os.putenv(key, value)
    else:
        environment = {**environment, **destinations}
    subprocess.run(
        [uv, "tool", "install", "--python", "3.13", source],
        env=environment,
        stdout=sys.stderr,
        check=True,
    )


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


def posix_publication_directory(root):
    from .posix_install import publication_directory

    return publication_directory(root)


def replace_posix(root, bins, install, verify):
    from .posix_install import anchor_for, publish_generation

    return publish_generation(anchor_for(root), bins, install, verify, publish, expected=root)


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


def main(uv, tools, bin_dir, source, data, revision=None, *, expected=None, environment=None):
    root, bins = Path(tools).resolve() / "dot-bridge", Path(bin_dir).resolve()
    if source in ("--schedules", "--preview-schedules"):
        uninstall_schedules(bins / "dot_bridge.exe", preview=source == "--preview-schedules")
        return
    with install_lock(root):
        if source != "--orphans":
            open_store(root, bins, data, installing=source not in ("--recover", "--recover-update", "--uninstall"))
        retire_orphans(root, bins, data)
        if source == "--orphans":
            return
        if source in ("--recover", "--recover-update", "--uninstall"):
            try:
                recover(root, bins)
            except PublicationDeferred:
                if source != "--recover-update":
                    raise
                verify_pending_install(root, bins, store(root) / ".dot-bridge-rollback")
                print("verified_pending")
                return
            adopt(root, bins)
            for reason, users, file in retire(root, bins, uninstall=source == "--uninstall"):
                found = ", ".join(owner_names(users or (holders(file) if file else [])))
                print(reason + (f" Close {found}." if found else ""))
            return

        def install(candidate, private_bin):
            install_candidate(uv, source, candidate, private_bin, environment=environment)

        def verify(candidate, private_bin):
            # The program writes UTF-8 with the letters of its folder.
            version = bind_candidate(candidate, private_bin, bins, source)
            if revision and revision.startswith("dot-bridge-v") and revision != "dot-bridge-v" + version:
                raise ValueError("Installed version differs from the requested tag.")
            for prefix in (current(root)[1], candidate):
                install_guard(prefix, root, bins)

        # Published releases and packaged wheels can finish switching held launchers in the background.
        # Keep the rollback behavior for an installation from a development checkout.
        finish = expected is not None or bool(revision) or source.lower().endswith(".whl")
        replace(root, bins, install, verify, finish=finish, adopt_uv=True, expected=expected)
        retire(root, bins)
        if any(root.parent.glob(EARLIER + "*")):
            print(
                "Running programs still use the previous version. "
                "Its folder leaves the uv tools folder at the first dot_bridge start after they exit."
            )


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["--finish"]:
            resume_publication(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
        else:
            main(*sys.argv[1:])
    except PublicationDeferred as exc:
        if not exc.selected:
            raise SystemExit(str(exc)) from None
        print(str(exc))
    except (BlockingIOError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
'@ | & $externalPython -IB -c 'import sys; STANDALONE_SOURCE=sys.stdin.buffer.read().decode(''utf-8-sig''); exec(STANDALONE_SOURCE)' $uv $toolDir $bin $InstallSource $env:LOCALAPPDATA $Ref
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
function Open-BridgeWriter([string]$Path, [IO.FileMode]$Mode) {
    $share = [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete
    $access = if ($Mode -eq [IO.FileMode]::Open) { [IO.FileAccess]::Read } else { [IO.FileAccess]::ReadWrite }
    $stream = [IO.FileStream]::new($Path, $Mode, $access, $share)
    try {
        $stream.Lock(0x40000000, 1)
        return $stream
    } catch {
        $stream.Dispose()
        if (($_.Exception.GetBaseException().HResult -band 0xffff) -in 32, 33) {
            throw 'Another installer or update runs. Retry after it finishes.'
        }
        throw
    }
}
$publicWriter = $null
$receiptWriter = $null
try {
    if (!$DryRun -and (!$Uninstall -or [IO.Directory]::Exists($bin))) {
        [void][IO.Directory]::CreateDirectory($bin)
        $publicWriter = Open-BridgeWriter (Join-Path $bin '.dot-bridge-public.lock') OpenOrCreate
        # An updater from 0.2.2 holds the receipt. Its public command predates the lock in the bin directory.
        $installedReceipt = Join-Path (Get-BridgeRoot) 'uv-receipt.toml'
        if ([IO.File]::Exists($installedReceipt)) { $receiptWriter = Open-BridgeWriter $installedReceipt Open }
    }
if (Test-BridgeRollback) {
    if ($DryRun) { Write-Output 'Interrupted update: the next install restores or cleans its rollback directory.'; exit 0 }
    if (!$Uninstall -and ($Sha256 -or $Ref -or $Source -like '*.whl')) {
        $recovery = @(Invoke-BridgeReplacement '--recover-update')
        $verifiedPending = $recovery -contains 'verified_pending'
        $recovery | Where-Object { $_ -ne 'verified_pending' } | Write-Output
    } else { Invoke-BridgeReplacement '--recover' }
}
$replaced = $false
$flags = @()
# After an update uv still knows the first installation alone. Its uninstall removes the public commands and leaves the
# generation that they started. Nothing can verify that one again, so uv installs anew and the next update retires it.
$commands = 'dot_bridge.exe', 'dot-bridge.exe', 'cg_profile.exe' | Where-Object { Test-Path -LiteralPath (Join-Path $bin $_) }
$abandoned = !$Uninstall -and !$commands -and (Test-Path -LiteralPath (Join-Path $toolDir '.dot-bridge-active'))
if ($verifiedPending -or (!$abandoned -and (Test-Path -LiteralPath (Join-Path (Get-BridgeRoot) 'uv-receipt.toml')))) {
    if ($Uninstall) {
        Assert-BridgeTool
        & $bridge post-install --uninstall --dry-run
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        $schedules = Join-Path $env:USERPROFILE '.local/state/dot_bridge/autostart'
        if (Test-Path -LiteralPath $schedules) { Invoke-BridgeReplacement '--preview-schedules' }
        if ($DryRun) { exit 0 }
        Assert-BridgeIdle
        Confirm-BridgeAction 'Detach this home and uninstall dot-bridge for all clients?'
        Assert-BridgeTool
        if ((Test-Path -LiteralPath (Join-Path $toolDir '.dot-bridge-active')) -or
            (Get-ChildItem -LiteralPath $toolDir, (Get-BridgeStore) -Directory -Filter '.dot-bridge-retire-*' | Where-Object { $_.Name -cmatch '^\.dot-bridge-retire-[0-9a-f]{16}([0-9a-f]{16})?$' })) {
            Invoke-BridgeReplacement '--uninstall'
        }
        if (Get-ChildItem -LiteralPath (Get-BridgeStore) -Directory -Filter '.dot-bridge-retire-*' | Where-Object { $_.Name -cmatch '^\.dot-bridge-retire-[0-9a-f]{16}([0-9a-f]{16})?$' }) {
            Write-Output 'A previous version could not be removed. This home is still attached. Resolve the issue above and rerun uninstall.'
            exit 12
        }
        Assert-BridgeTool
        & $bridge post-install --uninstall
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        Assert-BridgeTool
        if (Test-Path -LiteralPath $schedules) { Invoke-BridgeReplacement '--schedules' }
        $activeRoot = Get-BridgeRoot
        $activeTools = Split-Path -Parent $activeRoot
        $savedTools = $env:UV_TOOL_DIR
        try {
            $env:UV_TOOL_DIR = $activeTools
            & $uv tool uninstall dot-bridge
        } finally { $env:UV_TOOL_DIR = $savedTools }
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        $pointer = Join-Path $toolDir '.dot-bridge-active'
        if (Test-Path -LiteralPath $pointer) {
            $folder = Split-Path -Parent $activeTools
            Remove-BridgeFile $pointer
            foreach ($entry in 'dot_bridge.exe','dot-bridge.exe','cg_profile.exe') {
                Remove-BridgeFile (Join-Path $folder "bin/$entry")
            }
            # uv 0.14 leaves these two in a tools folder without a tool. This one belonged to this installation alone.
            # uv 0.12 takes the whole folder away with its last tool.
            foreach ($entry in '.gitignore', '.lock') { Remove-BridgeFile (Join-Path $activeTools $entry) }
            foreach ($dir in (Join-Path $folder 'bin'), $activeTools, $folder) {
                if ((Test-Path -LiteralPath $dir) -and !(Get-ChildItem -LiteralPath $dir -Force)) {
                    [IO.Directory]::Delete($dir)
                }
            }
        }
        $store = Get-BridgeStore
        if ($store -ne $toolDir) {
            Remove-BridgeFile (Join-Path $toolDir '.dot-bridge-store')
            if ((Test-Path -LiteralPath $store) -and !(Get-ChildItem -LiteralPath $store -Force)) { [IO.Directory]::Delete($store) }
        }
        Set-BridgeUserPath -Remove
        exit 0
    }
    if ($DryRun) {
        Assert-BridgeTool
        Write-Output 'The setup preview uses the currently installed tool only.'
        if ($Yes) { & $bridge post-install --dry-run --yes } else { & $bridge post-install --dry-run }
        exit $LASTEXITCODE
    }
    if (!$verifiedPending) { Assert-BridgeTool }
    Confirm-BridgeAction "Replace the installed dot-bridge tool with ${Source}?"
    $Source = Resolve-BridgeSource
    Invoke-BridgeReplacement $Source
    $script:Receipt = $null
    $script:AllowPending = $true
    $replaced = $true
} else {
    if ($Uninstall) {
        if (!$DryRun) { Set-BridgeUserPath -Remove }
        Write-Output 'No installed tool to remove.'
        exit 0
    }
    $library = Join-Path $toolDir ('dot-bridge/Lib/site-packages/av.libs/libwinpthread-1-2563ec9690e91111' + 'd7b5d9db5f397727.dll')
    if ($library.Length -ge 252) {
        Write-Output "The longest Windows library path needs $($library.Length) characters (limit 251): $library."
        Write-Output 'Set UV_TOOL_DIR to a shorter path and run the installer again.'
        exit 5
    }
    if ($DryRun) { Write-Output 'Initial install planned. Setup preview requires an installed tool.'; exit 0 }
}
$needsPath = ($env:PATH -split ';') -notcontains $bin
if (!$replaced) {
    $Source = Resolve-BridgeSource
    $savedPath = $env:PATH
    try {
        if ($needsPath) { $env:PATH += ";$bin" }
        & $uv tool install --python 3.13 @flags $Source
    } finally { $env:PATH = $savedPath }
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
Assert-BridgeTool
if (!$replaced) { Invoke-BridgeReplacement '--orphans' }
Write-Output "Tool directory: $bin"
Set-BridgeUserPath
if ($Yes) { & $bridge post-install --yes } else { & $bridge post-install }
$code = $LASTEXITCODE
# This script stops no program. It names those that still run the previous version, and older skills.
$check = 'import sys; import dot_bridge.updater as u; getattr(u, ''leftovers'', lambda *_: None)(*sys.argv[1:])'
& (Join-Path (Get-BridgeRoot) 'Scripts/python.exe') -IB -c $check $toolDir $bridge
if ($code -eq 15) {
    Write-Output 'dot_bridge is installed. The Codex CLI download failed. Run dot_bridge post-install when the release site is reachable.'
} elseif ($code -ne 0) {
    Write-Output "The installation is complete: $(& $bridge version). Only the setup check above has something left (exit $code)."
    # 10 is the sign-in and 11 a decision. Every other code would look like a failed installation.
    if ($code -ne 10 -and $code -ne 11) { $code = 13 }
}
exit $code
} finally {
    if ($receiptWriter) { $receiptWriter.Dispose() }
    if ($publicWriter) { $publicWriter.Dispose() }
}
