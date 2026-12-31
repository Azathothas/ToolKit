# SPDX-License-Identifier: 0BSD
"""Write an offline recovery recipe using only a POSIX shell, Git and tar."""

import hashlib
import json
import os
import posixpath
from pathlib import Path, PurePosixPath
from shlex import quote
import tarfile
import tempfile

from .profile_paths import make_directory, private_opener
from .fileio import retry_sharing_violation
from .guest_kit.save_rules import safe_setting


START = """#!/bin/sh
set -eu
umask 077
[ "$#" = 1 ] || [ "$#" = 2 ] || { echo 'Usage: restore.sh EMPTY_DIRECTORY [SNAPSHOT]' >&2; exit 2; }
case "$0" in */*) source_dir=${0%/*} ;; *) source_dir=. ;; esac
backup=$(CDPATH= cd -P "$source_dir" && pwd -P)
mkdir -p -- "$1"
CDPATH= cd -P -- "$1"
for entry in ./* ./.[!.]* ./..?*; do
    if [ -e "$entry" ] || [ -L "$entry" ]; then
        echo 'Restore needs an empty destination directory.' >&2; exit 1
    fi
done
manifest="$backup/manifest.json"
if [ "$#" = 2 ]; then
    case "$2" in *[!a-f0-9]*) exit 1 ;; esac
    [ "${#2}" = 64 ] || exit 1
    manifest="$backup/recipes/$2/manifest.json"
fi
IFS='"' read -r unused field unused snapshot unused a unused archive_hash unused s unused steps_hash unused < "$manifest"
[ "$#" = 1 ] || [ "$snapshot" = "$2" ] || exit 1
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
verify() {
    if command -v sha256sum >/dev/null 2>&1; then sum=$(sha256sum < "$1")
    else sum=$(shasum -a 256 < "$1"); fi
    [ "${sum%% *}" = "$2" ] || { echo 'Recovery checksum mismatch.' >&2; exit 1; }
}
if [ -n "$a" ]; then
    [ "$a" = archive_sha256 ] && [ "$s" = steps_sha256 ] || exit 1
    verify "$recipe/steps" "$steps_hash"
    verify "$recipe/files.tar" "$archive_hash"
fi
. "$recipe/steps"
"""


NAMED = 10  # So many entries for one reason are named one by one. More are summed by folder.


def by_folder(manifest):
    """The entries that were not saved, for a reader: a folder with a sum in place of thousands of files."""
    groups = {}
    for number, row in enumerate(manifest["skipped"]):
        groups.setdefault((row["reason"], row["partial"]), []).append((number, row))
    out = []
    for (reason, partial), rows in groups.items():
        if len(rows) <= NAMED or reason == "came with the machine":  # Those are sums already.
            out += rows
            continue
        for depth in (2, 1, 0):
            folders = {}
            for number, row in rows:
                folders.setdefault(folder_of(row["path"], manifest["roots"], depth), []).append((number, row))
            if len(folders) <= NAMED:
                break
        for folder, inside in folders.items():
            if len(inside) == 1:
                out += inside
                continue
            total = {"files": sum(row.get("files", 1) for _, row in inside)}
            if any("bytes" in row for _, row in inside):
                total["bytes"] = sum(row.get("bytes", 0) for _, row in inside)
            out.append((inside[0][0], dict(path=folder, reason=reason, partial=partial, **total)))
    return [row for _, row in sorted(out, key=lambda item: item[0])]


def folder_of(path, roots, depth):
    for root in roots:
        if path.startswith(root + "/"):
            return "/".join([root, *path[len(root) + 1 :].split("/")[:-1][:depth]])
    return "/".join(path.split("/")[:-1][: depth + 1]) or "/"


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
            yield f'verify "$objects/{bundle["sha256"]}" {bundle["sha256"]}'
            yield f'g bundle unbundle "$objects/{bundle["sha256"]}" >/dev/null'
        if pack := row.get("unreached", {}).get("sha256"):  # What was staged and dropped, or a dropped stash.
            yield f'verify "$objects/{pack}" {pack}'
            yield f'g index-pack --stdin < "$objects/{pack}" >/dev/null'
        if row["refs"]:  # One process for all. A ref has no blank and no line end in its name.
            yield "g update-ref --stdin <<'END OF REFS'"
            yield from (f"update {ref} {oid}" for ref, oid in row["refs"].items())
            yield "END OF REFS"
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
                yield f'verify "$objects/{row[kind]["sha256"]}" {row[kind]["sha256"]}'
                yield f'g apply --binary --whitespace=nowarn {options} "$objects/{row[kind]["sha256"]}"'
        for name, mode in row.get("modes", {}).items():
            path = quote(row["path"] + "/" + name)
            yield "safe_path " + path
            yield f"chmod {mode:o} {path}"
        for key, value in row.get("settings", []):
            if not safe_setting(key, value):
                raise ValueError("Invalid Git setting.")
            yield f"g config --local --add {quote(key)} {quote(value)}"
    for directory in manifest.get("directories", []):
        yield "safe_path " + quote(directory["path"])
    repositories = {row["path"] for row in manifest["repositories"]}
    for file in manifest["files"]:
        if file.get("replace_tracked") in repositories:
            # The checkout may put a symlink at this leaf. Unlink it without following it.
            yield "safe_path " + quote(posixpath.dirname(file["path"]))
            base = file["replace_tracked"]
            name = PurePosixPath(file["path"]).relative_to(base).as_posix()
            yield "repo=" + quote(base)
            # Clear cached checkout size before replacing a normalized file with its physical bytes.
            yield "g --literal-pathspecs ls-files --stage -z -- " + quote(name) + " | g update-index -z --index-info"
            yield "rm -f " + quote(file["path"])
        else:
            yield "safe_path " + quote(file["path"])
    yield 'tar -xkpf "$recipe/files.tar"'
    if manifest.get("links"):
        # Without this, ln of Git for Windows copies what a link names on this computer into the restored folder.
        yield 'if [ "${OS:-}" = Windows_NT ]; then MSYS=winsymlinks:nativestrict; export MSYS; fi'
    for link in manifest.get("links", []):
        # Last, so that nothing is ever written through one. A system without links still gets everything else.
        path = quote(link["path"])
        yield "safe_path " + quote(posixpath.dirname(link["path"]))
        yield "mkdir -p " + quote(posixpath.dirname(link["path"]))
        yield f"ln -s -- {quote(link['target'])} {path} 2>/dev/null || printf 'No link: %s\\n' {path} >&2"
    if manifest["skipped"]:
        result = dict(state="restored_with_exclusions", omissions=manifest["omissions"], excluded=by_folder(manifest))
        yield "printf '%s\\n' " + quote(json.dumps(result, ensure_ascii=True))


def sync_directory(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def prepare_restore(dest, manifest, data, atomic):
    recipes = dest / "recipes"
    make_directory(recipes, mode=0o700, exist_ok=True)
    if recipes.is_symlink():
        raise ValueError("Invalid recipe directory.")
    with tempfile.TemporaryDirectory(dir=recipes) as staging:
        # The complete directory is published before the manifest can refer to it.
        directory = Path(staging) / "recipe"
        make_directory(directory, mode=0o700)
        with (
            open(directory / "files.tar", "xb", opener=private_opener) as archive_file,
            tarfile.open(fileobj=archive_file, mode="w", encoding="utf-8", errors="surrogateescape") as archive,
        ):
            for folder in manifest.get("directories", []):
                item = tarfile.TarInfo(folder["path"])
                item.mode, item.type = folder["mode"], tarfile.DIRTYPE
                archive.addfile(item)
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
                        target = stream.read().decode("utf-8", "surrogateescape")
                        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(item.name), target))
                        if resolved.split("/")[0] != item.name.split("/")[0]:
                            raise ValueError("Link target outside recovery tree.")
                        item.type, item.linkname, item.size = tarfile.SYMTYPE, target, 0
                        archive.addfile(item)
                    else:
                        archive.addfile(item, stream)
        with open(directory / "steps", "xb", opener=private_opener) as steps:
            steps.write(("\n".join(commands(manifest)) + "\n").encode("utf-8", "surrogateescape"))
        hashes = {}
        for name, field in (("files.tar", "archive_sha256"), ("steps", "steps_sha256")):
            with (directory / name).open("r+b") as stream:
                os.fsync(stream.fileno())
                hashes[field] = hashlib.file_digest(stream, "sha256").hexdigest()
        snapshot = hashlib.sha256(
            data + bytes.fromhex(hashes["archive_sha256"]) + bytes.fromhex(hashes["steps_sha256"])
        ).hexdigest()
        header = json.dumps(dict(snapshot=snapshot, **hashes), separators=(",", ":")).encode()
        published = header[:-1] + b",\n" + data[1:]
        recipe = recipes / snapshot
        if recipe.exists():
            pinned = recipe / "manifest.json"
            if not pinned.exists():  # Upgrade an existing recipe without invalidating its current launcher.
                atomic(pinned, published)
                sync_directory(recipe)
            elif pinned.read_bytes() != published:
                raise ValueError("Damaged snapshot manifest. Choose a new save directory.")
            for name, field in (("files.tar", "archive_sha256"), ("steps", "steps_sha256")):
                with (recipe / name).open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != hashes[field]:
                        raise ValueError("Damaged recovery recipe. Choose a new save directory.")
        else:
            atomic(directory / "manifest.json", published)
            sync_directory(directory)
            retry_sharing_violation(lambda: directory.rename(recipe))
        sync_directory(recipes)
    atomic(dest / "restore.sh", START.encode(), 0o700)
    return published, snapshot
