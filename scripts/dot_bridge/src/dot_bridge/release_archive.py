# SPDX-License-Identifier: 0BSD
"""Verify a caller-pinned release ZIP before running its build. Also embedded in the two bootstrap scripts."""

import hashlib
import ntpath
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from email.parser import BytesParser
from http.client import HTTPException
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


def unpack_project(archive_file, tree):
    reserved = getattr(ntpath, "isreserved", lambda part: PureWindowsPath(part).is_reserved())
    with zipfile.ZipFile(archive_file) as archive:
        roots = {
            n[: -len("scripts/dot_bridge/pyproject.toml")]
            for n in archive.namelist()
            if re.fullmatch(r"(?:[^/]+/)?scripts/dot_bridge/pyproject\.toml", n)
        }
        if len(roots) != 1:
            raise ValueError("Cannot identify the project in the ZIP. Supply the full release archive.")
        prefix = roots.pop()
        for member in archive.infolist():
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
                path.mkdir(parents=True, exist_ok=True)
                continue
            mode = member.external_attr >> 16
            if mode & 0o170000 not in (0, 0o100000):
                raise ValueError("Unexpected archive file type. Check the release ZIP and retry.")
            path.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, path.open("xb") as destination:
                shutil.copyfileobj(source, destination)
            if mode & 0o111:
                path.chmod(0o700)
    return tree / "scripts/dot_bridge"


def prepared_wheel(uv, source, expected, cache, revision=""):
    expected = expected.lower()
    if not re.fullmatch("[0-9a-f]{64}", expected):
        raise ValueError("Supply the trusted 64-digit SHA-256 of the release ZIP.")
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    if cache.is_symlink() or (
        os.name == "posix" and (cache.stat().st_uid != os.getuid() or cache.stat().st_mode & 0o022)
    ):
        raise ValueError("The release wheel cache is writable by another user or linked. Check its permissions.")
    folder = cache / expected
    remote = source.startswith("https://")
    if remote and not re.fullmatch(
        r"https://github\.com/Azathothas/ToolKit/archive/[A-Za-z0-9._/-]+\.zip(?:#subdirectory=scripts/dot_bridge)?",
        source,
    ):
        raise ValueError("Download the mirror ZIP and pass its local path to the installer.")

    def cached():
        wheel = wheel_in(folder, revision)
        if folder.is_symlink() or file_hash(wheel) != (folder / "wheel.sha256").read_text(encoding="ascii"):
            raise ValueError(f"The cached wheel changed. Remove {folder} and retry.")
        return wheel

    if folder.is_dir():
        if not remote and file_hash(Path(source)) != expected:
            raise ValueError("Release ZIP SHA-256 mismatch. Check the archive against the published checksum.")
        return cached()
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory(dir=cache) as stage:
        scratch, output = Path(tmp), Path(stage) / "wheel"
        archive_file = scratch / "release.zip"
        stream = urllib.request.urlopen(source.partition("#")[0], timeout=60) if remote else open(source, "rb")
        with stream, archive_file.open("xb") as destination:
            shutil.copyfileobj(stream, destination, length=1024 * 1024)
        if file_hash(archive_file) != expected:
            raise ValueError("Release ZIP SHA-256 mismatch. Check the archive against the published checksum.")
        project = unpack_project(archive_file, scratch / "src")
        subprocess.run(
            [uv, "build", "--wheel", "--python", "3.13", "--out-dir", output, project], stdout=sys.stderr, check=True
        )
        wheel = wheel_in(output, revision)
        (output / "wheel.sha256").write_text(file_hash(wheel), encoding="ascii")
        try:
            output.rename(folder)
        except OSError:
            if not folder.is_dir():
                raise
            return cached()  # A concurrent installer published its verified build first.
        return folder / wheel.name


if __name__ == "__main__":
    try:
        uv, source, digest, cache, *ref = sys.argv[1:]
        print(prepared_wheel(uv, source, digest, Path(cache), *ref).name)
    except (OSError, ValueError, HTTPException, zipfile.BadZipFile, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"Cannot prepare the release wheel: {exc}") from None
