# SPDX-License-Identifier: 0BSD
"""Write an offline recovery recipe using only a POSIX shell, Git and tar."""

import hashlib
import os
import posixpath
from pathlib import Path
from shlex import quote
import tarfile
import tempfile


START = """#!/bin/sh
set -eu
umask 077
[ "$#" = 1 ] || { echo 'Usage: restore.sh EMPTY_DIRECTORY' >&2; exit 2; }
case "$0" in */*) source_dir=${0%/*} ;; *) source_dir=. ;; esac
backup=$(CDPATH= cd -P "$source_dir" && pwd -P)
CDPATH= cd -P "$1"
for entry in ./* ./.[!.]* ./..?*; do
    if [ -e "$entry" ] || [ -L "$entry" ]; then
        echo 'Restore needs an empty destination directory.' >&2; exit 1
    fi
done
IFS='"' read -r unused field unused snapshot unused < "$backup/manifest.json"
[ "$field" = snapshot ] && [ "${#snapshot}" = 64 ] || exit 1
case "$snapshot" in *[!a-f0-9]*) exit 1 ;; esac
recipe="$backup/recipes/$snapshot"
objects="$backup/objects"
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_ATTR_NOSYSTEM=1
export GIT_COMMITTER_NAME=restore GIT_COMMITTER_EMAIL=restore@localhost
safe_path() {
    part=$1
    while [ "$part" != . ]; do
        [ ! -L "$part" ] || { echo 'Restore path crosses a symbolic link.' >&2; exit 1; }
        case "$part" in */*) part=${part%/*} ;; *) part=. ;; esac
    done
}
g() { git -c core.hooksPath=/dev/null -c core.autocrlf=false -C "$repo" "$@"; }
. "$recipe/steps"
"""


def commands(manifest):
    names = [entry["path"] for group in ("files", "repositories") for entry in manifest[group]]
    if any(":" in name or "\\" in name for name in names):
        yield 'if [ "${OS:-}" = Windows_NT ]; then echo "These names require a POSIX filesystem." >&2; exit 1; fi'
    for row in sorted(manifest["repositories"], key=lambda r: r["path"].count("/")):
        yield "repo=" + quote(row["path"])
        yield 'safe_path "$repo"'
        bare = "--bare" if row["bare"] else ""
        yield f'git init -q --template= {bare} --object-format={row["format"]} "$repo"'
        if row["shallow"]:
            db = "$repo" if bare else "$repo/.git"
            yield "printf '%s\\n' " + " ".join(row["shallow"]) + f' > "{db}/shallow"'
        for bundle in row["bundles"]:
            yield f'g bundle unbundle "$objects/{bundle["sha256"]}" >/dev/null'
        for ref, oid in row["refs"].items():
            yield "g update-ref " + quote(ref) + " " + oid
        messages = row.get("stash_messages", ["recovered stash"] * len(row["stashes"]))
        for oid, message in reversed(list(zip(row["stashes"], messages, strict=True))):
            yield "g update-ref --create-reflog -m " + quote(message) + " refs/stash " + oid
        if row["branch"]:
            yield "g symbolic-ref HEAD " + quote(row["branch"])
        elif row["head"]:
            yield "g update-ref --no-deref HEAD " + row["head"]
        if not bare and row["head"]:
            yield "g read-tree --reset -u HEAD"
        for kind, options in (("staged", "--index"), ("unstaged", "")):
            if kind in row:
                yield f'g apply --binary --whitespace=nowarn {options} "$objects/{row[kind]["sha256"]}"'
        for name, mode in row.get("modes", {}).items():
            path = quote(row["path"] + "/" + name)
            yield "safe_path " + path
            yield f"chmod {mode:o} {path}"
    for file in manifest["files"]:
        yield "safe_path " + quote(file["path"])
    yield 'tar -xkpf "$recipe/files.tar"'


def prepare_restore(dest, manifest, data, atomic):
    snapshot = hashlib.sha256(data).hexdigest()
    recipes = dest / "recipes"
    recipes.mkdir(mode=0o700, exist_ok=True)
    if recipes.is_symlink():
        raise ValueError("Invalid recipe directory.")
    recipe = recipes / snapshot
    if not recipe.exists():
        with tempfile.TemporaryDirectory(dir=recipes) as staging:
            # The complete directory is published before the manifest can refer to it.
            directory = Path(staging) / "recipe"
            directory.mkdir(mode=0o700)
            with tarfile.open(directory / "files.tar", "w") as archive:
                for file in manifest["files"]:
                    item = tarfile.TarInfo(file["path"])
                    item.mode, item.size = file["mode"], file["bytes"]
                    with (dest / "objects" / file["sha256"]).open("rb") as stream:
                        if "hardlink" in file:
                            target = file["hardlink"]
                            if target not in archive.getnames():
                                raise ValueError("Missing hard link target.")
                            item.type, item.linkname, item.size = tarfile.LNKTYPE, target, 0
                            archive.addfile(item)
                        elif file.get("type") == "symlink":
                            target = os.fsdecode(stream.read())
                            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(item.name), target))
                            if resolved.split("/")[0] != item.name.split("/")[0]:
                                raise ValueError("Link target outside recovery tree.")
                            item.type, item.linkname, item.size = tarfile.SYMTYPE, target, 0
                            archive.addfile(item)
                        else:
                            archive.addfile(item, stream)
            (directory / "steps").write_bytes(os.fsencode("\n".join(commands(manifest)) + "\n"))
            directory.rename(recipe)
    atomic(dest / "restore.sh", START.encode(), 0o700)
    return b'{"snapshot":"' + snapshot.encode() + b'",\n' + data[1:]
