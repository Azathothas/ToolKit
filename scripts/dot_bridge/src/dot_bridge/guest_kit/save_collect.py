# SPDX-License-Identifier: 0BSD
"""Collection on the lease. This module also runs as a standalone program, behind the text of save_rules."""

import base64
from contextlib import contextmanager
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import zlib

from .save_rules import (
    AGAIN,
    below,
    beside_roots,
    BROUGHT,
    BROUGHT_BY,
    extra_root,
    CHANGED,
    CUT,
    dependency_children,
    GIT_MOVES,
    IGNORE,
    inside,
    inside_remade,
    screen_settings,
    read_included_settings,
    job_files,
    JOBS,
    LEFT,
    machine_start,
    made_by_git,
    NAME,
    NAMELESS,
    UNREACHED,
    UNREACHED_COUNT,
    UNREACHED_BYTES,
    WITHHELD,
    nested_includes,
    newer,
    outside,
    remote_refs,
    private_file,
    own_work,
    omitted_includes,
    parent_directory,
    SAVE,
    secret_path,
    SETUP,
    signature,
    stopped,
    store_of,
    TEMPORARY,
    TOO_LONG,
    FILE_LIMIT,
    verdict,
)

TOTAL_LIMIT = 256 * 1024 * 1024
BLOCK = 512 * 1024
LFS_LINE = re.compile(rb"^version https://git-lfs\.github\.com/spec/v1\r?$", re.M)


def survey(scan, until):
    """Walk the saved folders. Each file gets its verdict, and each folder that is left out is searched for repositories."""
    home, observed, entries, skip = scan["home"], scan["observations"], scan["directory_entries"], scan["skip"]
    start = scan["start"] = machine_start(scan)
    places, temporary = beside_roots(scan)
    extra, told, bares = scan["extra"], scan["told"], scan["bares"] = {}, [], {}
    scan["fresh"] = None
    scan["closed"] = []
    scan["temporary"] = temporary
    counts, loose, empty, left = {}, [], [], set()
    tallies = []

    def note(path, reason, partial, info=None):
        row = counts.setdefault((path, reason), [False, 0, 0])
        row[:] = row[0] or partial, row[1] + 1, row[2] + (info.st_size if info else 0)

    def new(path):
        """If anything in it is newer than the lease."""
        try:
            for folder, names, files in os.walk(path):
                if any(os.lstat(os.path.join(folder, name)).st_ctime_ns > start for name in files):
                    return True
        except OSError:
            return True
        return False

    def total(folder):
        files = size = 0
        for name, _, names in os.walk(folder):
            if time.monotonic() > until:
                return
            for item in names:
                try:
                    size += os.lstat(os.path.join(name, item)).st_size
                    files += 1
                except OSError:
                    pass
        return files, size

    covered_targets = set((*scan["roots"], *temporary))

    def follow(path):
        """What a link leads to outside of the saved folders is walked once, like a folder of its own."""
        target = Path(os.path.realpath(path))
        if secret_path(scan, path):
            scan["closed"].append(target)
        if target.parts[1:2] in (("proc",), ("sys",), ("dev",)):
            return
        if target in covered_targets or any(parent in covered_targets for parent in target.parents):
            return
        try:
            info = target.lstat()
        except FileNotFoundError:
            return
        except OSError as exc:
            skip(path, "link to something that is " + (exc.strerror or "unreadable"), True)
            return
        if any(target in root.parents for root in (*scan["roots"], *temporary)):
            skip(path, "link to a folder that holds the saved ones", True)
        elif stat.S_ISDIR(info.st_mode):
            covered_targets.add(target)
            extra[target] = None
            stack.append((target, info.st_dev, "save"))
        elif info.st_ctime_ns > start:
            covered_targets.add(target)
            extra[target] = None
            action, reason, top = verdict(scan, target, info)
            if action == SAVE:
                loose.append(target)
            else:
                note(top, reason, action == NAME, info)

    stack = [(root, root.stat().st_dev, "save") for root in [*scan["roots"], *temporary] if root.is_dir()][::-1]
    root_names = {str(root) for root in (*scan["roots"], *temporary)}
    limit = min(until, scan["until"])
    while stack:
        folder, device, mode = stack.pop()
        if time.monotonic() > limit:
            for rest, _, _ in [(folder, 0, 0), *stack]:
                skip(rest, "not looked at, because the time for the look was over", True)
            break
        if mode == "search" and not bares:
            children = dependency_children(folder, device, root_names)
            if children is not None:
                stack.extend((child, device, mode) for child in children)
                continue
        folder = Path(folder)
        temp = inside(folder, temporary)
        home_of = next((top for top in (folder, *folder.parents) if top in bares), None) if bares else None
        inner = folder.relative_to(home_of).parts if home_of else ()
        fanout = len(inner) == 2 and inner[0] == "objects" and re.fullmatch("[0-9a-f]{2}", inner[1])
        try:
            info = folder.lstat()
            loose_objects = False
            if fanout:
                with os.scandir(folder) as contents:
                    items = list(contents)
                names = sorted(item.name for item in items)
                loose_objects = all(
                    re.fullmatch("[0-9a-f]{38}([0-9a-f]{24})?", item.name) and item.is_file(follow_symlinks=False)
                    for item in items
                )
            elif mode == "search" and not home_of:
                # The totals already include ordinary files. Only links, directories and repository markers
                # can lead to additional work in a tree that the package manager can reproduce.
                with os.scandir(folder) as contents:
                    names = sorted(
                        item.name
                        for item in contents
                        if item.name in (".git", "HEAD", "objects", "refs")
                        or item.is_symlink()
                        or item.is_dir(follow_symlinks=False)
                    )
            else:
                names = sorted(os.listdir(folder))
        except OSError as exc:
            try:
                old = folder.lstat().st_ctime_ns <= start and (temp or below(folder, home, BROUGHT))
            except OSError:
                old = temp or home_of and made_by_git(scan, folder)  # It was temporary.
            if not old:
                skip(folder, exc.strerror or "unreadable", True)
            continue
        if mode != "search" and not temp:
            observed[str(folder)], entries[str(folder)] = signature(info), names
        if loose_objects:
            note(folder, "Git metadata", False)
            continue
        bare = {"HEAD", "objects", "refs"} <= set(names) and not (inner and store_of(folder))
        if bare or ".git" in names:
            scan["check"](folder, bare)
        if bare:  # Worktrees, notes and data can lie beside what Git makes here, and below each of its folders.
            bares[folder] = True
        elif ".git" in names:
            mode = "git" if mode == "save" else mode
        ours = inner and inner[0] in (
            "objects",
            "refs",
            "branches",
            "hooks",
            "info",
            "logs",
            "worktrees",
            "modules",
            "lfs",
        )
        if not names and not ours and mode != "search" and folder not in (*scan["roots"], *temporary):
            if info.st_ctime_ns > start or not (temp or below(folder, home, BROUGHT) or extra_root(scan, folder)):
                empty.append(folder)
        for name in names:
            path = folder / name
            if name == ".git":
                if mode == "git":
                    note(path, "Git metadata", False)
                continue
            if path in scan["roots"] or path in temporary:
                continue
            try:
                info = path.lstat()
            except OSError as exc:
                if not temp and not ((home_of or bare) and made_by_git(scan, path)):
                    skip(path, exc.strerror or "unreadable", True)
                continue
            if not stat.S_ISDIR(info.st_mode):
                action = IGNORE
                if mode != "search" and (home_of or bare) and made_by_git(scan, path):
                    note(path, "Git metadata", False, info)
                    continue
                if mode == "git":
                    told.append(path)
                    action = SAVE
                elif mode == "save":
                    action, reason, top = verdict(scan, path, info)
                    if action == SAVE:
                        loose.append(path)
                    else:
                        note(top, reason, action == NAME, info)
                        if reason == BROUGHT_BY and not temp or below(path, home, (".ssh",)):
                            observed[str(path)] = signature(info)
                if stat.S_ISLNK(info.st_mode) and (action == SAVE or info.st_ctime_ns > start):
                    follow(path)
                continue
            if bare and mode == "search" and name == "objects":
                continue
            if info.st_dev != device:
                skip(path, "another file system", True)
                continue
            below_it = mode
            if mode != "search":
                action, reason, top = verdict(scan, path, info)
                if action == IGNORE:
                    below_it = "search"
                    left.add(path)
                    row = counts.setdefault((top, reason), [False, 0, 0])
                    tallies.append((path, row))
                    if reason in (LEFT, "declared output"):
                        continue
            stack.append((path, device, below_it))
    while scan["queue"]:
        scan["check"](*scan["queue"].pop())

    def watch(repo, *, store=False):
        """The last look has to notice work that begins in a repository which is left out as clean."""
        changed_store = False
        for folder, inner, files in os.walk(repo):
            entries[folder] = sorted(inner + files)
            if folder.endswith(".git") or (store and Path(folder) == repo):
                inner[:] = [name for name in inner if name != "objects"]
            for name in ("", *files):
                item = os.path.join(folder, name) if name else folder
                info = os.lstat(item)
                observed[item] = signature(info)
                if store and info.st_ctime_ns > start:
                    changed_store = True
        return changed_store

    def own(found, path, store):
        """If a repository in a folder that is left out has anything that its tool or its remote cannot give again."""
        if found.get("problem"):
            return True
        if (store.is_dir() or not store.exists()) and private_file(scan, store if store.exists() else path):
            return True
        cargo = inside(path, (home / ".cargo/git",))
        if cargo and not found["stashes"] and set(found["files"]) <= {".cargo-ok"} and found["uncommitted"] < 2:
            commit = scan["run"](path, "rev-parse", "-q", "--verify", "HEAD").strip()
            if not found["unpushed"] or commit.startswith(path.name) or path.parent == cargo / "db":
                return False  # Cargo checks a commit out into a folder of its name and leaves this mark.
        if own_work(found):
            # uv clones from its own folder db, so a checkout has the commits of a folder here. It names it by its commit.
            uv, clean = home / ".cache/uv/git-v0", not found["stashes"] and not found["uncommitted"]
            made = clean and path.is_relative_to(uv / "checkouts")
            head = scan["run"](path, "rev-parse", "-q", "--verify", "HEAD").strip() if made else ""
            return not (path.parent == uv / "db" or made and head.startswith(path.name))
        bare = not (path / ".git").exists()
        ignored = "" if bare else scan["run"](path, "ls-files", "-oiz", "--exclude-standard")
        return any(not inside_remade((path / name).parent, (path,), home) for name in ignored.split("\0") if name)

    kept = []
    changed_stores = {}
    for found in scan["repos"]:
        path = Path(found["path"])
        temp = inside(path, temporary)
        top = temp or below(path, home, BROUGHT) or extra_root(scan, path)
        searched_only = inside(path, left)
        store = path / ".git"
        changed_store = False
        try:
            if (top or searched_only) and not found.get("problem") and (store.is_file() or store.is_symlink()):
                store = Path(
                    scan["run"](path, "rev-parse", "--path-format=absolute", "--git-common-dir").removesuffix("\n")
                )
                if store not in changed_stores:
                    changed_stores[store] = watch(store, store=True)
                changed_store = changed_stores[store]
            if top and not changed_store and not new(path):
                note(top, BROUGHT_BY, False)
                continue
            if (temp or searched_only) and not own(found, path, store):
                if temp and not searched_only:
                    counts[path, AGAIN] = [False, 0, 0]
                    tallies.append((path, counts[path, AGAIN]))
                watch(path)
                continue
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass  # Nobody knows, so it is collected.
        kept.append(found)
    other = outside(scan, places, start, until) + stopped(home)
    # Discovery has a short wall-clock deadline. Yield to other work for the tally and archive afterwards.
    os.nice(15)
    if shutil.which("ionice"):
        subprocess.run(["ionice", "-c3", "-p", str(os.getpid())], capture_output=True)
    # The size of an excluded tree is for the receipt. Search every root for work before spending time on it.
    for folder, row in tallies:
        row[1:] = map(sum, zip(row[1:], total(folder) or (0, 0)))
    rows = [
        dict(path=str(path), reason=reason, partial=partial, **({"files": files, "bytes": size} if files else {}))
        for (path, reason), (partial, files, size) in counts.items()
    ]
    scan["skipped"] += rows + other
    scan["loose"], scan["lost"], scan["empty_dirs"] = loose, kept, empty
    # What the last look finds in places that nobody watches file by file.
    since = scan["began"]
    names = "|".join(re.escape(str(top)) for top in temporary)
    scan["looks"] = [
        [[*newer(scan, places, since), "-print0"], SETUP.pattern],
        [
            [*newer(scan, temporary, since, "-type", "f", "-user", str(os.getuid())), "-print0"],
            rf"({names})/({TEMPORARY.pattern})(/.*)?|.*\.(lock|lck|pid)",
        ],
        [["find", *map(str, scan["roots"]), "-name", ".git", "-newerct", f"@{since / 1e9:.6f}", "-print0"], r"(?!)"],
    ]
    if not temporary:
        del scan["looks"][1]
    if not places:
        del scan["looks"][0]
    scan["calm"] = [r".*\.log(\.\d+)?", job_files(), rf"{re.escape(str(home / JOBS))}/.*", {}]


def lines(items):
    return "".join(item + "\n" for item in items).encode()


GIT = ["git"]
for setting in ("core.fsmonitor=false", "core.hooksPath=/dev/null", "pack.threads=1", "gc.auto=0"):
    GIT += ["-c", setting]


class Collection:
    def __init__(self, directory, scan, until):
        self.directory = directory
        self.scan = scan
        self.until = until
        self.total = 0
        self.known = {}
        self.sizes = set()
        self.untracked, self.ignored, self.looked = [], [], set()
        self.hardlinks, self.tracked = {}, set()
        self.stores, self.commons, self.private = [], {}, {}
        self.histories, self.screened, self.withheld = {}, set(), 0
        self.includes = {}
        self.included = scan["included_settings"] = set()
        self.manifest = dict(
            version=1, roots=list(map(str, scan["roots"])), repositories=[], files=[], skipped=scan["skipped"]
        )
        self.manifest.update(temporary=list(map(str, scan["temporary"])), links=[])

    def remaining(self):
        seconds = self.until - time.monotonic()
        if seconds <= 0:
            raise ValueError("time limit")
        return seconds

    def artifact(self, value):
        size = len(value)
        if size > FILE_LIMIT:
            raise ValueError("one-file size limit")
        whole = hashlib.sha256(value).hexdigest()
        if whole in self.known:  # A second copy costs nothing.
            return dict(self.known[whole])
        if self.total + size > TOTAL_LIMIT:
            raise ValueError("total size limit")
        self.total += size
        blocks = []
        for offset in range(0, size, BLOCK):
            block = value[offset : offset + BLOCK]
            digest = hashlib.sha256(block).hexdigest()
            path = self.directory / digest
            if not path.exists():
                path.write_bytes(block)
            blocks.append(digest)
        self.sizes.add(size)
        self.known[whole] = dict(bytes=size, sha256=whole, blocks=blocks)
        return dict(self.known[whole])

    def calm(self, path):
        """A log, or a file of a running job: it is saved as it was, and what is added later is no lost work."""
        pattern, names, jobs = self.scan["calm"][:3]
        return bool(re.fullmatch(rf"{pattern}|{jobs}", str(path))) or str(path) in names

    def owned(self, path):
        """If Git keeps this for a repository without a work folder, which is collected by itself."""
        return made_by_git(self.scan, path)

    def omit(self, path, reason, partial=True, size=None):
        row = dict(path=str(path), reason=reason, partial=partial)
        self.scan["skipped"].append({**row, **({} if size is None else {"files": 1, "bytes": size})})

    def extra(self, repo, name, value, mode=0o600):
        """Something of a repository that is kept as a file to read. Nothing of it runs on the computer of the user."""
        path = f"patches/{self.location(repo)}/.saved/{name}"
        self.manifest["files"].append(dict(path=path, mode=mode, **self.artifact(value)))

    def order(self, path):
        """What a size limit drops last: the work folder and repositories, then the home, then what Git ignores
        (2, set where it is found), then tools, then temporary files."""
        if any(path.is_relative_to(top) for top in (self.scan["shm"], *self.scan["temporary"])):
            return 4
        if path.is_relative_to(self.scan["work"]):
            return 0
        return 3 if below(path, self.scan["home"], BROUGHT) else 1

    def location(self, path):
        if ".git" in (parts := path.parts):  # A work folder in there. No restore writes below that name.
            parts = ("dot.git" if part == ".git" else part for part in parts[1:])
            return str(Path("external", *parts))
        for root, label in zip((self.scan["work"], self.scan["home"], self.scan["shm"]), ("workspace", "home", "shm")):
            if path.is_relative_to(root):
                return str(Path(label) / path.relative_to(root))
        return str(Path("external") / path.relative_to("/"))

    def link(self, path, parent, before, where=None):
        target = os.readlink(path.name, dir_fd=parent)
        resolved = (path.parent / target).resolve()
        if where:
            if secret_path(self.scan, resolved):
                self.omit(path, "credential")
                return
            looked = (*self.scan["roots"], *self.scan["temporary"])
            if (
                not inside(resolved, looked)
                and not extra_root(self.scan, resolved)
                and resolved.exists()
                and resolved.stat().st_ctime_ns > self.scan["start"]
            ):
                self.omit(path, "link to something outside the saved folders")
        if (
            where
            or os.path.isabs(target)
            or not any(path.is_relative_to(root) and resolved.is_relative_to(root) for root in self.scan["roots"])
        ):
            # A link stays a link. The walk has followed it to what lies there.
            self.scan["observations"][str(path)] = signature(before)
            self.manifest["links"].append(dict(path=where or self.location(path), target=target))
            return
        if signature(before) != signature(path.lstat()):
            raise ValueError("changed during read")
        self.scan["observations"][str(path)] = signature(before)
        self.manifest["files"].append(
            dict(path=self.location(path), mode=0o777, type="symlink", **self.artifact(os.fsencode(target)))
        )

    def exclusion(self, path):
        """(reason, if it is partial) for a path that Git told about, or None."""
        try:
            info = path.lstat()
        except OSError:
            info = None
        action, reason, _ = verdict(self.scan, path, info, repo=True)
        return None if action == SAVE else (reason, action == NAME)

    def file(self, path, *, replace_tracked=False, repo=True):
        if path in self.included:
            return  # Already collected as Git settings.
        size, where = None, self.private.get(path)
        try:
            if repo and (why := self.exclusion(path)):
                self.omit(path, *why)
                return
            if not repo and secret_path(self.scan, path):  # A second link can have told so after the walk.
                self.omit(path, "credential", True, path.lstat().st_size)
                return
            self.remaining()
            with parent_directory(path) as parent:
                before = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if stat.S_ISLNK(before.st_mode):
                    self.link(path, parent, before, where)
                    return
                if not stat.S_ISREG(before.st_mode):
                    self.omit(path, "special file")
                    return
                size = before.st_size
                if size > FILE_LIMIT:
                    raise ValueError("one-file size limit")
                if self.total + size > TOTAL_LIMIT and size not in self.sizes:
                    raise ValueError("total size limit")
                with os.fdopen(
                    os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent), "rb"
                ) as source:
                    same = signature(before) == signature(os.fstat(source.fileno()))
                    value = source.read(size)
                    same = same and len(value) == size and signature(before) == signature(path.lstat())
            self.scan["observations"][str(path)] = signature(before)
            if not same:
                self.omit(path, CHANGED, not self.calm(path), len(value))
            if before.st_blocks * 512 < before.st_size:
                self.omit(path, "sparse file restored densely", False)
            mode = 0o600 if where else before.st_mode & 0o777
            row = dict(path=where or self.location(path), mode=mode, **self.artifact(value))
            if re.fullmatch(self.scan["calm"][0], str(path)):
                self.scan["calm"][3][str(path)] = row["sha256"]
            if replace_tracked:
                row["replace_tracked"] = self.location(replace_tracked)
            self.manifest["files"].append(row)
            if before.st_nlink > 1:
                self.hardlinks.setdefault((before.st_dev, before.st_ino), []).append((path, before, row))
        except (OSError, ValueError, RuntimeError) as exc:
            self.omit(path, str(exc), True, size)

    def git(self, repo, *args, env=None, output=None, data=None, optional=False):
        proc = subprocess.run(
            [*GIT, "-C", repo, *args],
            input=data or b"",
            stdout=output or subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=self.remaining(),
        )
        if optional and proc.returncode == 1:
            return b""
        if proc.returncode:
            raise ValueError("git " + args[0] + " failed")
        return proc.stdout

    def history(self, repo, scratch, row):
        def git(*args, **kw):
            return self.git(repo, *args, **kw)

        fmt = git("rev-parse", "--show-object-format").decode().strip()
        shadow = scratch / "history"
        self.git(scratch, "init", "--bare", "--template=", "--object-format=" + fmt, str(shadow))
        objects = git("rev-parse", "--path-format=absolute", "--git-path", "objects")[:-1]
        # Use an environment variable so object directories with a newline also work.
        env = dict(os.environ, GIT_OBJECT_DIRECTORY=os.fsdecode(objects))

        isolated = functools.partial(self.git, shadow, env=env)

        shallow = Path(os.fsdecode(git("rev-parse", "--path-format=absolute", "--git-path", "shallow")[:-1]))
        row["shallow"] = shallow.read_text().splitlines() if shallow.exists() else []
        if row["shallow"]:
            (shadow / "shallow").write_text("\n".join(row["shallow"]) + "\n")
        row["format"] = fmt
        if row["head"] != git("rev-parse", "-q", "--verify", "HEAD", optional=True).decode().strip():
            raise ValueError("HEAD changed during read")  # The patches belong to the one before.
        refs = git("for-each-ref", "--format=%(refname) %(objectname)", "refs/heads", "refs/tags", "refs/remotes")
        row["refs"] = dict(os.fsdecode(line).split(" ") for line in refs.splitlines())
        row["stashes"] = (
            git("reflog", "show", "--format=%H", "refs/stash").decode().splitlines()
            if git("for-each-ref", "refs/stash")
            else []
        )
        row["stash_messages"] = (
            [os.fsdecode(msg) for msg in git("reflog", "show", "--format=%gs", "refs/stash").split(b"\n")[:-1]]
            if row["stashes"]
            else []
        )
        known = [*row["stashes"], *([row["head"]] if row["head"] else [])]
        extra = git("rev-list", "--reflog", "--not", "--all", "--stdin", data=lines("^" + oid for oid in known))
        row["refs"].update({"refs/rescue/" + oid: oid for oid in extra.decode().splitlines()})
        for entry in git("for-each-ref", "--format=%(refname) %(objectname)").splitlines():
            ref, _, oid = os.fsdecode(entry).partition(" ")
            if ref != "refs/stash" and not ref.startswith(("refs/heads/", "refs/tags/", "refs/remotes/")):
                row["refs"]["refs/rescue/" + ref.removeprefix("refs/")] = oid
        ids = sorted({*row["refs"].values(), *known})
        found = isolated("cat-file", "--batch-check=%(objectname) %(objecttype)", data=lines(x + "^{}" for x in ids))
        commits = {
            oid: line.split()[0] for oid, line in zip(ids, found.decode().splitlines()) if line[-7:] == " commit"
        }
        for ref, oid in list(row["refs"].items()):
            if oid not in commits:
                self.omit(str(repo) + " " + ref, "tag has no commit tree to inspect", True)
                del row["refs"][ref]
        tips = sorted({*row["refs"].values(), *known})
        row["bundles"] = []
        if not tips:
            return
        # A commit that no branch of a remote has is only here. The others are kept too, if they fit.
        remotes = remote_refs(lambda *args: os.fsdecode(git(*args)))
        without = lines("^" + oid for oid in sorted(set(remotes.values())))
        listed = git("rev-list", "--boundary", "--stdin", data=lines(tips) + without).decode().split()
        local = [oid for oid in listed if oid[0] != "-"]
        edge = {oid[1:] for oid in listed if oid[0] == "-"}
        self.screen(repo, scratch, isolated, local)
        own = set(local)
        pushed = {tip for tip in tips if commits[tip] not in own}
        base = edge | pushed

        def bundle(kind, ids, without=""):
            isolated("update-ref", "--stdin", data=lines(f"create refs/rescue/{kind}/{oid} {oid}" for oid in ids))
            path = scratch / (kind + ".bundle")
            cut = ["--not", f"--glob=refs/rescue/{without}/*"] if without else []
            asked = (f"--glob=refs/rescue/{kind}/*", *cut)
            try:
                isolated("bundle", "create", str(path), *asked)
            except ValueError:  # The system ends Git at that size, and Git does not say why.
                if int(isolated("rev-list", "--objects", "--disk-usage", *asked)) > FILE_LIMIT * 0.9:
                    raise ValueError(TOO_LONG) from None
                raise
            if path.stat().st_size > FILE_LIMIT:
                raise ValueError(TOO_LONG)
            return dict(kind="base" if kind == "base" else "local", **self.artifact(path.read_bytes()))

        shared = set()
        if base:
            shared = set(git("rev-list", "--stdin", data=lines(sorted(base))).decode().split())
        row["refs"].update({ref: oid for ref, oid in remotes.items() if oid in shared})
        total = self.total
        try:
            with self.within(0.6):
                if base:
                    row["bundles"].append(bundle("base", sorted(base)))
                if not set(tips) <= base:
                    row["bundles"].append(bundle("local", tips, "base" if base else ""))
            return
        except (OSError, ValueError, subprocess.TimeoutExpired):
            row["bundles"], self.total = [], total
            if not base:
                raise
        # Too large or too slow. What is on the remote is not lost with the machine, so the history begins there.
        mine = {ref: oid for ref, oid in row["refs"].items() if ref not in remotes}
        tips = sorted({*mine.values(), *known})
        edge |= {commits[tip] for tip in tips if commits[tip] not in own}
        row["shallow"] = sorted({*row["shallow"], *edge})
        (shadow / "shallow").write_text("\n".join(row["shallow"]) + "\n")
        kept = set(isolated("rev-list", "--stdin", data=lines(tips)).decode().split())
        row["refs"] = {**mine, **{ref: oid for ref, oid in remotes.items() if oid in kept}}
        row["bundles"].append(bundle("short", tips))
        self.omit(repo, CUT, False)

    def screen(self, repo, scratch, git, commits):
        """The rules for the files of commits that only this machine has: one stream for all of them."""
        commits = [oid for oid in commits if oid not in self.screened]
        if not commits:
            return
        source = scratch / "commits"
        source.write_bytes(lines(commits))
        paths, blobs, excluded = set(), {}, set()

        def out(name, reason):
            if name not in excluded:
                self.omit(repo / os.fsdecode(name), reason + " in Git history", True)
                excluded.add(name)

        # A merge tells what no parent has. The rest of it is in a commit of its own, here or on the remote.
        asked = ("diff-tree", "--stdin", "-r", "-c", "--root", "--raw", "-z", "--no-renames", "--no-abbrev")
        parts = self.stream(scratch / "history", source, *asked, "--no-commit-id", env=git.keywords["env"])
        for head in parts:
            name = next(parts)
            fields = head.lstrip(b":").split()
            count = (len(fields) - 1) // 2
            mode, oid = fields[count - 1], fields[2 * count - 1]
            if mode in (b"000000", b"160000"):
                continue
            blobs.setdefault(oid, name)
            if name not in paths:
                paths.add(name)
                if secret_path(self.scan, repo / os.fsdecode(name)):
                    out(name, "credential")
        small, names = [], list(blobs)
        for at in range(0, len(names), 50_000):
            some = b"\n".join(names[at : at + 50_000]) + b"\n"
            for line in git("cat-file", "--batch-check=%(objectname) %(objectsize)", data=some).splitlines():
                oid, size = line.split()
                if not size.isdigit():
                    raise ValueError("an object of the history is missing")
                if int(size) > FILE_LIMIT:
                    out(blobs[oid], "one-file size limit")
                elif 40 < int(size) <= 1024:
                    small.append(oid)
        for at in range(0, len(small), 20_000):
            some = b"\n".join(small[at : at + 20_000]) + b"\n"
            text, place = git("cat-file", "--batch", data=some), 0
            if LFS_LINE.search(text):
                while place < len(text):
                    end = text.index(b"\n", place)
                    oid, _, size = text[place:end].split()
                    place = end + 2 + int(size)
                    if LFS_LINE.search(text[end + 1 : place - 1]):
                        self.omit(repo / os.fsdecode(blobs[oid]), "LFS payload outside Git history", True)
        if excluded:
            raise ValueError("repository history contains excluded paths")
        self.screened.update(commits)

    def stream(self, repo, source, *args, env=None):
        """The parts of what Git prints, as they come: a long history does not have to fit into the memory."""
        with source.open("rb") as stdin:
            proc = subprocess.Popen(
                [*GIT, "-C", repo, *args], stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env
            )
        timer = threading.Timer(self.remaining(), proc.kill)
        timer.start()
        try:
            rest = b""
            while data := proc.stdout.read1(1024 * 1024):
                *parts, rest = (rest + data).split(b"\0")
                yield from parts
            if proc.wait() or rest:
                self.remaining()
                raise ValueError("git " + args[0] + " failed")
        finally:
            timer.cancel()
            proc.kill()
            proc.wait()

    @contextmanager
    def within(self, part):
        """So much of the time that is left for this step, so that the files still get theirs."""
        until = self.until
        self.until = time.monotonic() + self.remaining() * part
        try:
            yield
        finally:
            self.until = until

    def metadata(self, repo, row):
        common = Path(os.fsdecode(self.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")[:-1]))
        private = Path(os.fsdecode(self.git(repo, "rev-parse", "--absolute-git-dir")[:-1]))
        observed = self.scan["observations"]
        for root in {private, common}:
            for name in ("HEAD", "index", "packed-refs", "shallow", "config", "refs", "logs", "reftable"):
                path = root / name
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    observed.setdefault(str(path), None)
                    continue
                observed.setdefault(str(path), signature(info))
                if stat.S_ISDIR(info.st_mode):
                    directories = self.scan["directory_entries"]
                    directories.setdefault(str(path), os.listdir(path))
                    for child in path.rglob("*"):
                        try:
                            child_info = child.lstat()
                            names = os.listdir(child) if stat.S_ISDIR(child_info.st_mode) else None
                        except FileNotFoundError:
                            continue  # A lock of Git. The last look compares the names again.
                        observed.setdefault(str(child), signature(child_info))
                        if names is not None:
                            directories.setdefault(str(child), names)
        if private != common:
            self.omit(repo / ".git", "linked worktree restored independently", False)
        elif (repo / ".git").is_file() and self.git(repo, "rev-parse", "--show-superproject-working-tree").strip():
            self.omit(repo / ".git", "submodule restored independently", False)
        row["settings"] = []
        row["store"] = common
        row["head"] = self.git(repo, "rev-parse", "-q", "--verify", "HEAD", optional=True).decode().strip()
        row["branch"] = os.fsdecode(self.git(repo, "symbolic-ref", "-q", "HEAD", optional=True)).rstrip("\n")
        self.settings(repo, common / "config", "git-config", row["settings"])
        self.settings(repo, private / "config.worktree", "git-config-worktree")
        if private == common or common not in self.commons:
            self.commons[common] = repo
        for name in (
            "MERGE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "BISECT_START",
            "rebase-merge",
            "rebase-apply",
            "sequencer",
        ):
            if (private / name).exists():
                self.omit(private / name, "unfinished Git operation", True)

    def settings(self, repo, source, name, safe=None, *, data=None):
        """The settings of one file. The ones in `safe` are restored, the others are kept to be read."""
        if data is None and not source.is_file():
            return
        while data is None and os.path.lexists(source.parent / name.rpartition("/")[2]):
            name += "-settings"  # The user has a file of that name there.
        entries = self.git(
            "/", "config", "--no-includes", "--file", str(source) if data is None else "-", "--list", "-z", data=data
        )
        contents = source.read_bytes() if data is None else data
        others, notes, withheld, includes = screen_settings(source, entries, contents, self.scan["credentials"], safe)
        self.withheld += withheld
        self.includes.update(dict.fromkeys(includes, repo))
        if includes and data is None:
            self.includes.update(dict.fromkeys(nested_includes(self.git, source), repo))
        if notes and self.scan["credentials"]:
            self.extra(repo, name + "-comments", b"\n".join(notes) + b"\n")  # git config --list leaves them out.
        else:
            self.withheld += len(notes)
        if others:  # They can run programs, so the restore does not put them into force.
            self.extra(repo, name, b"\0".join(others) + b"\0")

    def collect_includes(self, waiting):
        """Screen included settings only where the survey would otherwise collect a file."""
        candidates = {*self.scan["loose"], *self.scan["told"], *self.private}
        # The survey only searches dependency trees for repositories. Git enumerates their files later.
        worktrees = {repo for repo, row in waiting if not row["bare"]}
        repositories = {Path(row["path"]) for row in self.scan["repos"]}
        occupied = set(self.private.values())
        while self.includes:
            path, repo = self.includes.popitem()
            if path in self.included:
                continue
            candidate = path in candidates
            if not candidate and (tree := next((p for p in path.parents if p in repositories), None)) in worktrees:
                candidate = (
                    ".git" not in path.relative_to(tree).parts
                    and not self.inside_remade(path.parent, tree)
                    and path.is_file()
                )
            if candidate and (why := self.exclusion(path)):
                self.omit(path, *why)
            elif candidate:
                try:
                    info, data = read_included_settings(path, FILE_LIMIT)
                    name = f"git-config-include-{len(self.included) + 1}"
                    prefix = f"patches/{self.location(repo)}/.saved/"
                    while any(item == prefix + name or item.startswith(prefix + name + "/") for item in occupied):
                        name += "-settings"
                    self.settings(repo, path, name, data=data)
                    self.scan["observations"][str(path)] = signature(info)
                    self.omit(path, f"screened as included Git settings ({name})", False)
                except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                    self.omit(path, self.problem(exc))
            self.included.add(path)

    def git_folder(self, repo, store, under=""):
        """What the user put or changed in a folder that Git keeps for itself. It goes beside the hooks, to be read.

        In a repository without a work folder the walk has judged every file, so only the hooks and
        the stores of submodules are left."""
        walked = any(top in self.scan["bares"] for top in (store, *store.parents))
        stack = [store / name for name in ("hooks", "modules", "worktrees")] if walked else [store]
        while stack:
            folder = stack.pop()
            self.remaining()
            parts = folder.relative_to(store).parts
            try:
                info, names = folder.lstat(), sorted(os.listdir(folder))
            except FileNotFoundError:
                continue
            except OSError as exc:
                self.omit(folder, exc.strerror or "unreadable")
                continue
            if "modules" in parts and {"HEAD", "objects", "refs"} <= set(names):
                self.stores.append((repo, folder, under + "/".join(parts) + "/"))
                continue
            if ".git" in names and folder != store:
                if not any(found["path"] == str(folder) for found in self.scan["lost"]):
                    self.omit(folder, "a repository inside the folder of Git", True)
                continue  # Collected by itself.
            self.scan["observations"].setdefault(str(folder), signature(info))
            self.scan["directory_entries"].setdefault(str(folder), names)
            for name in names:
                path = folder / name
                try:
                    mode = path.lstat().st_mode
                except OSError:
                    continue  # A lock or a temporary file of Git.
                if stat.S_ISDIR(mode):
                    if not walked or parts[:1] != ("hooks",):
                        stack.append(path)
                    continue
                hook = parts == ("hooks",) and not name.endswith(".sample")
                if hook if walked else hook or not made_by_git(self.scan, path, store):
                    place = under + "/".join((*parts, name))
                    self.private[path] = f"patches/{self.location(repo)}/.saved/{place}"
                    self.ignored.append(path)

    def git_folders(self):
        for store, repo in self.commons.items():
            payload = store / "lfs/objects"
            if any(names for _, _, names in os.walk(payload)):  # The history names each one that was never pushed.
                self.omit(payload, "LFS payload of commits that are on the remote", False)
            try:
                self.git_folder(repo, store)
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                self.omit(store, self.problem(exc), True)
        for repo, store, under in self.stores:  # It grows while it is read: a submodule can have its own.
            if store in self.commons:
                continue
            # Git keeps the repository of a submodule when its work folder is gone.
            try:
                self.git_folder(repo, store, under)
                self.settings(repo, store / "config", under + "git-config")
                git = functools.partial(self.git, "/", f"--git-dir={store}", "--work-tree=/")
                without = lines("^" + oid for oid in set(remote_refs(lambda *args: os.fsdecode(git(*args))).values()))
                own = git("rev-list", "-n1", "HEAD", "--branches", "--tags", "--reflog", "--stdin", data=without)
                own = own or git("for-each-ref", "refs/stash")
                if not own:
                    lost = git("rev-list", "--objects", "--no-object-names", "--all", "--reflog").split()
                    lost = self.unreached(git, set(lost)).values()
                    self.name_unreached(store, [size for _, size in lost])
            except (OSError, ValueError, subprocess.TimeoutExpired):
                own = True
            self.omit(store, "repository of a submodule without a work folder" if own else AGAIN, bool(own))
        stores = {*self.commons, *self.scan["bares"], *(store for _, store, _ in self.stores)}
        self.scan["calm"].append([GIT_MOVES.pattern, sorted(map(str, stores))])

    def unreached(self, git, reached):
        """{name: (kind, size)} of the objects of a store that are not in `reached`."""
        every = ("cat-file", "--batch-all-objects", "--unordered")
        found = {}
        for line in git(*every, "--batch-check=%(objectname) %(objecttype) %(objectsize)").splitlines():
            name, kind, size = line.split()
            if name not in reached:
                found[name] = kind, int(size)
        folder = Path(os.fsdecode(git("rev-parse", "--path-format=absolute", "--git-path", "objects")[:-1]))
        shared = folder / "info/alternates"
        if found and shared.is_file():  # Those are kept by another repository.
            for line in filter(None, shared.read_bytes().splitlines()):
                env = dict(os.environ, GIT_OBJECT_DIRECTORY=str(folder / os.fsdecode(line)))
                for name in git(*every, "--batch-check=%(objectname)", env=env).split():
                    found.pop(name, None)
        return found

    def credentials_in(self, git, repo, store, found):
        """(which of these objects have the name of a credential, in one of the folders among them or in the index of a
        work folder that is gone, all that have a name there)."""
        if self.scan["credentials"]:
            return set(), found
        trees = [name for name, (kind, _) in found.items() if kind == b"tree"]
        secret, inner, judged = set(), {}, {}
        out = git("cat-file", "--batch", data=b"".join(name + b"\n" for name in trees)) if trees else b""
        at = 0
        for tree in trees:
            at = out.index(b"\n", at) + 1
            end = at + found[tree][1]
            while at < end:
                zero = out.index(b"\0", at)
                entry = os.fsdecode(out[at:zero].split(b" ", 1)[1])
                at = zero + 1 + len(tree) // 2
                child = out[zero + 1 : at].hex().encode()
                inner.setdefault(tree, []).append(child)
                if entry not in judged:
                    judged[entry] = secret_path(self.scan, repo / entry)
                if judged[entry]:
                    secret.add(child)
            at = end + 1
        for index in store.glob("worktrees/*/index"):
            env = dict(os.environ, GIT_INDEX_FILE=str(index))
            for line in filter(None, git("ls-files", "-s", "-z", env=env).split(b"\0")):
                head, entry = line.split(b"\t", 1)
                child = head.split()[1]
                inner.setdefault(index, []).append(child)
                if secret_path(self.scan, repo / os.fsdecode(entry)):
                    secret.add(child)
        stack = list(secret)
        while stack:
            more = [child for child in inner.get(stack.pop(), ()) if child not in secret]
            secret.update(more)
            stack += more
        return secret & found.keys(), {child for children in inner.values() for child in children}

    def keep_unreached(self):
        """What was staged and dropped, or is left of a dropped stash: no name leads there, and Git deletes it some day.

        Every used repository has such objects, so they never keep a machine. The save takes them after all files."""
        for store, histories in self.histories.items():
            repo, row = histories[0]
            git = functools.partial(self.git, repo)
            try:
                tips = {oid for _, r in histories for oid in (*r["refs"].values(), *r["stashes"], r["head"]) if oid}
                reached, sign = set(), ""
                for folder, _ in histories:  # The index of a work folder that is gone keeps nothing for the save.
                    data = "".join(f"{sign}{oid}\n" for oid in tips).encode()
                    walk = ("rev-list", "--objects", "--no-object-names", "--single-worktree", "--indexed-objects")
                    walk += () if sign else ("--remotes",)  # Those need no save.
                    reached.update(self.git(folder, *walk, "--stdin", data=data).split())
                    sign = "^"
                found = self.unreached(git, reached)
                secret, named = self.credentials_in(git, repo, store, found)
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                self.omit(store / "objects", f"{UNREACHED}: {self.problem(exc)}", True)
                continue
            if secret:
                self.omit(store / "objects", "credential in " + UNREACHED, True, sum(found[x][1] for x in secret))
            nameless = {name for name, (kind, _) in found.items() if kind == b"blob" and name not in named} - secret
            self.name_unreached(store, [found[name][1] for name in nameless], NAMELESS)
            left = sorted(
                found.keys() - secret - nameless, key=lambda name: (found[name][0] == b"blob", found[name][1], name)
            )
            taken, size = [], 0
            for name in left[:UNREACHED_COUNT]:
                size += found[name][1]
                if size > UNREACHED_BYTES:
                    break
                taken.append(name)
            if taken:
                try:
                    pack = git("pack-objects", "--stdout", "-q", data=b"".join(name + b"\n" for name in taken))
                    row["unreached"] = self.artifact(pack)
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    taken = []
            self.name_unreached(store, [found[name][1] for name in left[len(taken) :]])

    def name_unreached(self, store, sizes, reason=UNREACHED):
        if sizes:
            row = dict(path=str(store / "objects"), reason=reason, partial=False, files=len(sizes), bytes=sum(sizes))
            self.scan["skipped"].append(row)

    def inside_remade(self, path, repo):
        return inside_remade(path, (repo,), self.scan["home"])

    def ignore(self, path, repo):
        """What Git ignores can be the only copy of something: a data set, results, a local setting."""
        if self.inside_remade(path, repo):
            return  # The walk named it.
        stack = [path]
        while stack:
            item = stack.pop()
            self.remaining()
            if item in self.looked or self.owned(item):
                continue  # Git names an untracked folder with only ignored files, and then each of them again.
            self.looked.add(item)
            try:
                if item.is_symlink() or not item.is_dir():
                    self.ignored.append(item)
                elif not self.exclusion(item):  # Else the walk named it.
                    names = os.listdir(item)
                    # Another repository below this one is collected by itself.
                    if ".git" not in names and not {"HEAD", "objects", "refs"} <= set(names):
                        stack += [item / name for name in names]
            except OSError as exc:
                self.omit(item, exc.strerror or "unreadable", True)

    def changes(self, repo, scratch, row):
        index = Path(os.fsdecode(self.git(repo, "rev-parse", "--path-format=absolute", "--git-path", "index")[:-1]))
        env = dict(os.environ, GIT_INDEX_FILE=str(scratch / "index"), GIT_LITERAL_PATHSPECS="1")
        index_before = signature(index.stat()) if index.exists() else None
        if index_before:
            shutil.copyfile(index, env["GIT_INDEX_FILE"])

        def git(*args, **kw):
            return self.git(repo, *args, env=env, **kw)

        for name in git("ls-files", "-oz", "--exclude-standard").split(b"\0"):
            path = repo / os.fsdecode(name)
            if name and not name.endswith(b"/") and not self.inside_remade(path.parent, repo) and not self.owned(path):
                self.untracked.append(path)
        self.tracked.update(str(repo / os.fsdecode(name)) for name in git("ls-files", "-z").split(b"\0") if name)
        for name in git("ls-files", "-oiz", "--directory", "--exclude-standard").split(b"\0"):
            if name:
                self.ignore(repo / os.fsdecode(name), repo)

        if git("ls-files", "--unmerged", "-z"):
            # Patches cannot represent a multi-stage index. Keep the user's current working bytes.
            for raw in filter(None, git("ls-files", "-z", "--deduplicate").split(b"\0")):
                path = repo / os.fsdecode(raw)
                if os.path.lexists(path) and not path.is_dir():
                    self.file(path, replace_tracked=repo)
                else:
                    self.omit(path, "unmerged worktree deletion or directory", True)
            raise ValueError("unmerged index")
        flags = git("ls-files", "-vz").split(b"\0")
        for entry in flags:
            if entry and (entry[:1] == b"S" or entry[:1].islower()) and os.path.lexists(repo / os.fsdecode(entry[2:])):
                git("update-index", "--no-assume-unchanged", "--", entry[2:])
                git("update-index", "--no-skip-worktree", "--", entry[2:])
        for kind, extra in (("staged", ["--cached"]), ("unstaged", [])):
            options = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--ignore-submodules=dirty", *extra]
            names = git(*options, "--name-only", "-z").split(b"\0")
            allowed = []
            before = {}
            for name in filter(None, map(os.fsdecode, names)):
                why = self.exclusion(repo / name)
                if why:
                    self.omit(repo / name, *why)
                else:
                    path = repo / name
                    info = path.lstat() if os.path.lexists(path) else None
                    if kind == "unstaged" and info and stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                        # Archive the working inode only after checking all of its aliases.
                        continue
                    if kind == "unstaged" and info and info.st_size > FILE_LIMIT:
                        self.omit(path, "one-file size limit", True)
                        continue
                    if kind == "staged":
                        size = git("ls-files", "--stage", "--", name)
                        if size and not size.startswith(b"160000 "):
                            size = int(git("cat-file", "-s", size.split()[1]))
                            if size > FILE_LIMIT:
                                self.omit(path, "one-file size limit", True)
                                # An unstaged patch on top of this index would have a missing base.
                                raise ValueError("staged file exceeds size limit")
                    before[path] = signature(info) if info else None
                    allowed.append(name)
            if allowed:
                patch = scratch / kind
                with patch.open("wb") as out:
                    git(*options, "--binary", "--full-index", "--", *allowed, output=out)
                if patch.stat().st_size > FILE_LIMIT:
                    raise ValueError("patch size limit")
                for path, original in before.items():
                    if original != (signature(path.lstat()) if os.path.lexists(path) else None):
                        self.omit(path, "changed during read", True)
                        raise ValueError("worktree changed while collecting patches")
                row[kind] = self.artifact(patch.read_bytes())
        tracked = git("ls-files", "-z", "--deduplicate")
        attrs = git(
            "check-attr", "--stdin", "-z", "text", "eol", "filter", "ident", "working-tree-encoding", data=tracked
        ).split(b"\0")
        raw = {name for name, value in zip(attrs[0::3], attrs[2::3]) if value not in (b"unset", b"unspecified")}
        for entry in filter(None, git("ls-files", "--eol", "-z").split(b"\0")):
            info, name = entry.split(b"\t", 1)
            if info.split()[1] in (b"w/crlf", b"w/mixed"):
                raw.add(name)
        row["modes"] = {}
        for name in filter(None, tracked.split(b"\0")):
            path = repo / os.fsdecode(name)
            if not self.exclusion(path) and os.path.lexists(path):
                tracked_info = path.lstat()
                self.scan["observations"].setdefault(str(path), signature(tracked_info))
                mode = tracked_info.st_mode
                if stat.S_ISREG(mode):
                    if name in raw or tracked_info.st_nlink > 1:
                        self.file(path, replace_tracked=repo)
                    else:
                        if tracked_info.st_blocks * 512 < tracked_info.st_size:
                            self.omit(path, "sparse file restored densely", False)
                        row["modes"][os.fsdecode(name)] = mode & 0o777
        if index_before != (signature(index.stat()) if index.exists() else None):
            raise ValueError("index changed during read")
        if row.get("head", "") != git("rev-parse", "-q", "--verify", "HEAD", optional=True).decode().strip():
            raise ValueError("HEAD changed during read")

    @staticmethod
    def problem(exc):
        return "time limit" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)

    def repositories(self, waiting):
        for repo, row in waiting:
            store = row.pop("store")
            try:
                with tempfile.TemporaryDirectory(dir=self.directory) as temporary, self.within(0.7):
                    self.history(repo, Path(temporary), row)
                self.manifest["repositories"].append(row)
                first = self.commons[store] == repo  # The main work folder gets the objects of all.
                self.histories.setdefault(store, []).insert(0 if first else 99, (repo, row))
                continue
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                self.omit(repo, "Git history: " + self.problem(exc), True)
            try:
                for kind in ("staged", "unstaged"):
                    if kind in row:
                        path = "patches/" + row["path"] + "/" + kind + ".patch"
                        self.manifest["files"].append(dict(path=path, mode=0o600, **row[kind]))
                if not row["bare"]:
                    captured = {item["path"] for item in self.manifest["files"]}
                    for name in filter(None, self.git(repo, "ls-files", "-z", "--deduplicate").split(b"\0")):
                        path = repo / os.fsdecode(name)
                        if self.location(path) not in captured and os.path.lexists(path) and not path.is_dir():
                            self.file(path)
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                self.omit(repo, self.problem(exc), True)

    def collect(self):
        waiting = []
        for found in sorted(self.scan["lost"], key=lambda found: self.order(Path(found["path"]))):
            repo = Path(found["path"])
            try:
                if secret_path(self.scan, repo):
                    self.omit(repo, "credential")
                    continue
                if found.get("problem"):
                    raise ValueError(found["problem"])
                row = dict(
                    path=self.location(repo),
                    bare=self.git(repo, "rev-parse", "--is-bare-repository").strip() == b"true",
                )
                self.metadata(repo, row)
                waiting.append((repo, row))
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                self.omit(repo, self.problem(exc), True)
        self.git_folders()
        if not self.scan["credentials"]:
            self.includes.update(omitted_includes(self.scan, self.git, {repo for repo, _ in waiting}))
        if self.includes:
            self.collect_includes(waiting)
        for repo, row in waiting:
            if not row["bare"]:
                try:
                    with tempfile.TemporaryDirectory(dir=self.directory) as temporary:
                        self.changes(repo, Path(temporary), row)
                except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                    self.omit(repo, "worktree: " + self.problem(exc), True)
        if self.withheld:
            row = dict(path="Git settings", reason=WITHHELD, partial=False, files=self.withheld)
            self.scan["skipped"].append(row)
        self.manifest["directories"] = []
        for path in self.scan["empty_dirs"]:
            try:
                with parent_directory(path) as parent:
                    info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                    if not stat.S_ISDIR(info.st_mode):
                        raise ValueError("directory changed during collection")
                self.manifest["directories"].append(dict(path=self.location(path), mode=info.st_mode & 0o777))
            except (OSError, ValueError) as exc:
                self.omit(path, str(exc), True)
        ranked, taken = [], set()
        told = ((self.untracked, 0, 0), (self.ignored, 2, 2), (self.scan["loose"], 0, 4))
        for found, least, most in told:
            for path in found:
                if path in taken:
                    continue
                taken.add(path)
                try:
                    size = path.lstat().st_size
                except OSError:
                    size = 0  # file() says what is wrong with it.
                rank = self.order(path)
                ranked.append(
                    (rank if rank >= 3 else min(max(rank, least), most), size, str(path), found is not told[2][0])
                )
        # What is new in a work folder comes before any history: a long one must not cost it its time. Then the small
        # files first, so that one large one never costs a thousand others their place.
        new = set(map(str, self.untracked))
        for _, _, path, repo in sorted(item for item in ranked if item[2] in new):
            self.file(Path(path), repo=repo)
        self.repositories(waiting)
        for _, _, path, repo in sorted(item for item in ranked if item[2] not in new):
            self.file(Path(path), repo=repo)
        self.keep_unreached()
        withheld = set()
        for group in self.hardlinks.values():
            first = group[0][2]
            if any(
                info.st_nlink != len(group)
                or signature(info) != signature(group[0][1])
                or row["sha256"] != first["sha256"]
                for _, info, row in group
            ):
                for path, _, row in group:
                    self.omit(path, "hard link with uncollected or changed aliases", True)
                    withheld.add(row["path"])
            else:
                for _, _, row in group[1:]:
                    row["hardlink"] = first["path"]
        self.manifest["files"] = [row for row in self.manifest["files"] if row["path"] not in withheld]
        # The walk has seen every file. One that Git did not list and nothing else covers must not go without a word.
        saved = {row["path"] for row in (*self.manifest["files"], *self.manifest["links"])}
        covered = {row["path"] for row in self.manifest["skipped"]}
        for path in self.scan["told"]:
            if str(path) in self.tracked or self.location(path) in saved:
                continue
            if covered.isdisjoint(map(str, (path, *path.parents))) and os.path.lexists(path):
                self.omit(path, "not listed by Git", True, path.lstat().st_size)
        named = {}  # The walk and Git both meet an untracked file of a repository.
        for row in self.manifest["skipped"]:
            named.setdefault((row["path"], row["reason"], row["partial"]), {}).update(row)
        self.manifest["skipped"] = list(named.values())
        return self.manifest


def small_groups(manifest):
    limit = BLOCK // 2 if manifest.get("pack_version") == 2 else 4096
    sizes = {
        row["sha256"]: row["bytes"]
        for row in manifest["files"]
        if type(row["bytes"]) is int and 0 < row["bytes"] <= limit
    }
    if len(sizes) < 32:
        return
    group = []
    offset = 0
    for digest, size in sizes.items():
        if offset + size > BLOCK:
            yield group
            group = []
            offset = 0
        group.append((digest, offset, size))
        offset += size
    yield group


def prepare(directory, scanner, credentials):
    import resource

    os.umask(0o077)
    directory.mkdir(mode=0o700)
    resource.setrlimit(resource.RLIMIT_FSIZE, (FILE_LIMIT, FILE_LIMIT))
    os.environ.update(
        GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1"
    )
    until = time.monotonic() + 290
    scope = dict(saving=True, credentials=credentials, observations={}, directory_entries={}, signature=signature)
    scope["stage"] = directory
    scope["remote_refs"] = remote_refs
    scope["began"] = directory.lstat().st_ctime_ns
    sudo = shutil.which("sudo") and subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0
    scope["sudo"] = ["sudo", "-n"] if sudo else []
    began = time.monotonic()
    exec(scanner, scope)
    survey(scope, until)
    looked = time.monotonic()
    manifest = Collection(directory, scope, until).collect()
    (directory / "observed").write_text(
        json.dumps([scope["observations"], scope["directory_entries"], scope["looks"], scope["calm"]])
    )
    manifest["pack_version"] = 2
    for i, group in enumerate(small_groups(manifest)):
        with (directory / ("pack-" + str(i))).open("wb") as pack:
            for digest, _, _ in group:
                pack.write((directory / digest).read_bytes())
        manifest["packed"] = True
    data = json.dumps(manifest, sort_keys=True).encode()
    (directory / "manifest").write_bytes(data)
    receipt = dict(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
    receipt["seconds"] = {"look": round(looked - began, 1), "read": round(time.monotonic() - looked, 1)}
    if len(data) <= 64 * 1024:
        receipt["inventory"] = data.decode("ascii")
    elif len(packed := base64.b64encode(zlib.compress(data))) <= 64 * 1024:
        receipt["packed"] = packed.decode("ascii")  # One login less than to fetch it.
    print(json.dumps(receipt))
