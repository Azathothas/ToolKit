# SPDX-License-Identifier: 0BSD
"""What a save takes from a lease, what it names and what it leaves out: the rules of save_collect.

A program for the lease has the text of this file before that of save_collect."""

import base64
import functools
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import shutil
import ssl
import stat
import subprocess
import sys
import time

# Exact paths that the bridge or the platform keeps for this one machine. Some hold its keys, and they change all the time.
RUNTIME = (".dtn", ".dtn-k", ".dtn-tailbridge", ".local/state/browser", ".codex/auth.json", ".codex/tmp")
RUNTIME += (".local/state/dot-bridge-cloud-worker", ".local/share/dot-bridge-cloud-worker")
# What the bridge itself makes in the home folder of each machine. It is no work of a user, and another machine has its
# own. The one list for every look that decides or tells what an end would lose.
OWN_HOME = (*RUNTIME, ".local/state/dot-bridge-group", ".ssh/dot-bridge-group.conf")
OWN_HOME += (".local/state/dot-bridge-enrollments", ".local/state/dot-bridge-shares")
RUNTIME_WORK = (".dot-bridge-lease", ".dot-bridge-setup.json", ".dot-bridge-setup", "compute-guest-in")
# The installation of a machine puts files here. What nobody changed since came with the machine. Elsewhere, and in doubt,
# a file is the user's.
BROUGHT = (
    *(".local/opt", ".local/bin", ".local/share", ".cargo", ".rustup", ".npm", ".agents", ".pki", ".codex"),
    *(".config", ".docker", ".gitconfig", ".bashrc", ".profile", ".bash_logout"),
)
# The place and the name of what Git makes in a repository without a work folder: made_by_git().
GIT_FORM = re.compile(
    r"(([A-Z]+_)*HEAD|AUTO_MERGE|MERGE_(MODE|MSG|AUTOSTASH|RR)|SQUASH_MSG|(COMMIT|TAG|NOTES)_EDITMSG|BISECT_(LOG|START|NAMES|TERMS|RUN|EXPECTED_REV|ANCESTORS_OK)|config(\.worktree)?|index|sharedindex\.\w+|packed-refs"
    r"|shallow|gc\.(log|pid)|commondir|gitdir|locked|objects/([0-9a-f]{2}/[0-9a-f]{38,62}|pack/(multi-pack-index(-[0-9a-f]{40,64}\.(bitmap|rev)|\.d/multi-pack-index-(chain|[0-9a-f]{40,64}\.(midx|bitmap|rev)))?|pack-[0-9a-f]{40}([0-9a-f]{24})?\.(pack|idx|rev|bitmap|keep|promisor|mtimes))"
    r"|info/(packs|(http-)?alternates|commit-graph(s/(commit-graph-chain|graph-[0-9a-f]{40}([0-9a-f]{24})?\.graph))?))|refs/.+|logs/(HEAD|refs/.+)|hooks/[^/]+|info/refs"
    r"|(rebase-merge|rebase-apply|sequencer|reftable|lfs/objects|fsmonitor--daemon)/.+)(\.lock)?"
)
# What Git has there for a moment only: locks and files that it is still writing.
GIT_PASSING = re.compile(
    r"(([A-Z]+_)*HEAD|config(\.worktree)?|index|packed-refs|shallow|gc\.(pid|log)|refs/.+)\.lock|gc\.pid|packed-refs\.new"
    r"|(shallow|sharedindex|info/refs)_\w{6}|index\.stash\.\d+(\.lock)?|next-index-\d+\.lock"
    r"|objects/((maintenance|schedule)\.lock|([0-9a-f]{2}/)?tmp_obj_\w{6}|(tmp_objdir-[a-z-]+|incoming)-\w{6}(/.*)?"
    r"|info/(packs_\w{6}|commit-graph\.lock|commit-graphs/(commit-graph-chain\.lock|tmp_graph_\w{6}))"
    r"|pack/(tmp_(pack|idx|rev|bitmap|mtimes|midx)_\w{6}|\.tmp-\d+-pack-.*|multi-pack-index\.lock"
    r"|multi-pack-index\.d/(multi-pack-index-chain\.lock|tmp_midx_\w{6})))"
)
# What may come and go in a store without any work of the user: those, and objects, which its maintenance packs anew.
GIT_MOVES = re.compile(
    rf"(worktrees/[^/]+/)?({GIT_PASSING.pattern}|info/refs|objects/[0-9a-f][0-9a-f]|(?=objects/)({GIT_FORM.pattern}))"
)
GIT_LINE = re.compile(rb"ref: |[0-9a-f]{40}([0-9a-f]{24})?(\s|$)")
CHANGED = "changed while it was read"
SAVE, NAME, IGNORE = "save", "name", "ignore"
BROUGHT_BY = "came with the machine"
# Package caches. The other folders that a tool makes again from saved files: remade().
AGAIN = "can be made again"
CACHES = (".cache", ".npm/_cacache", ".npm/_logs", ".npm/_npx", "go/pkg", ".cargo/registry", ".cargo/git")
PYTHON_PROJECT = ("requirements*.txt", "requirements*.in", "pyproject.toml", "uv.lock", "Pipfile", "Pipfile.lock")
# Beside the home and /workspace: where a user with sudo puts data. /etc, /usr and the packages of the system are not here.
PLACES = ("/srv", "/opt", "/mnt", "/media", "/root", "/home", "/usr/local", "/var/www", "/var/tmp", "/tmp")
# What is new in a folder named tmp and belongs to the login user is saved, after everything else.
PLACES += ("/var/lib/postgresql", "/var/lib/mysql", "/var/lib/redis", "/var/lib/mongodb")
SYSTEM = (
    "bin boot dev etc home lib lib32 lib64 libx32 lost+found media mnt opt proc root run sbin snap srv sys tmp usr var"
)
OUTSIDE = "outside the saved folders"
SETUP = re.compile(r"/opt/dot-bridge-cloud-worker/.*|/root/\.ssh/authorized_keys")
# These are ours only with the content that the setup of this guest gave them. The PC knows it (OURS).
CERTIFICATE = re.compile(r"/usr/local/share/ca-certificates/(compute-proxy|podos-vm-seed-([0-9A-F]{32}))\.crt")
LINK = "/usr/local/lib/dot-bridge-link"
OURS = {"certificate": None, "link": None}
TREE = ""  # A test puts the places of a guest below a folder of its own.
TEMPORARY = re.compile(
    r"\.?dot-bridge-(save|kit|cw)[-.]\w+(\.check)?|\.dtn-id-helper|codex-(browser-use|daemon-\d+|environment-executor\.log)"
    r"|codex-bwrap-synthetic-mount-targets-\d+|caas-prefix-transfer-server\.log|\.dotnet|sites-preview-relay(\.lock)?"
    r"|hsperfdata_\w+|node-compile-cache|snap-private-tmp|systemd-private-[0-9a-f]{32}-.*|\.(X11|ICE|XIM|font)-unix"
    r"|pytest-of-\w+"
)
LEFT = "files of the platform and locks"
DOCKER = "/var/run/docker.sock"
CONTAINERS = ".local/share/containers/storage"
ROOT_KEYS = ("sudo", "-n", "cat", "/root/.ssh/authorized_keys")
CARGO_LOCKS = (".cargo/.package-cache", ".cargo/.package-cache-mutate", ".cargo/.global-cache")
JOBS = ".local/state/dot-bridge/jobs"
SETTING = re.compile(
    r"user\.(name|email)|init\.defaultbranch|fetch\.prune|pull\.(rebase|ff)|push\.(default|autosetupremote)"
    r"|branch\..+\.(remote|merge|rebase)|remote\..+\.(url|pushurl|fetch|tagopt)",
    re.I | re.S,
)


TAKEN_OUT = "(taken out)"
# A login in an address: with a password, or one for a web address, where a token can stand in place of the name.
LOGIN = re.compile(r"((?:\bhttps?://(?=[^/\s@]+@)|\b[a-z][a-z0-9+.-]*://(?=[^/\s@]*:[^/\s@]*@)))[^/\s]+@", re.I)
# What is still one after that: a password with a slash in it.
REST = re.compile(r"https?://[^\s]*@|://[^\s@]*:[^\s@]*@", re.I)
SECRET_SETTING = re.compile(r"token|secret|pass|private|extraheader|api-?key|cookie|auth$", re.I)
FILE_LIMIT = 128 * 1024 * 1024
TOO_LONG = (
    f"larger than the {FILE_LIMIT // 1024**2} MiB for one file, and no remote has it. Push it, or copy the folder"
)
CUT = "older history, which is on the remote"
# Git objects that no name leads to: so many of them, the small ones first, and so many bytes go into a save.
UNREACHED_COUNT, UNREACHED_BYTES = 20_000, 16 * 1024 * 1024
UNREACHED = "Git objects that nothing reaches"
NAMELESS = (
    "Git objects without a name, for example a file that was staged and dropped. Nobody can tell whether one is a "
    "credential, so only --include-credentials saves them"
)
WITHHELD = (
    "values and comments of Git settings that can hold a login or run a program. Their names are in the save, only "
    "--include-credentials saves them"
)
NOT_SAVED = "(not saved)"
# Settings that hold no password and run no program. Of every other one only the name is kept.
HARMLESS = re.compile(
    r"core\.(?!(sshcommand|askpass|gitproxy|hookspath|fsmonitor|editor|pager)$).+"
    r"|remote\..+\.(url|pushurl|fetch|push|tagopt|prune|prunetags|mirror|promisor|partialclonefilter)"
    r"|(merge|diff)\.(?!(.+\.)?(driver|command|textconv|external|guitool|tool)$).+"
    r"|lfs\.(?!customtransfer|extension).+|submodule\.(?!.+\.update$).+"
    r"|(user|branch|pull|push|rebase|fetch|init|color|gui|commit|tag|log|status|index|pack|gc|extensions|advice|rerere|i18n)\..+",
    re.I | re.S,
)


def kept_setting(key, value):
    """(the name, the value or None if only the user can say that it may leave the machine). Logins are taken out."""
    name, bare = (LOGIN.sub(lambda found: found[1] + TAKEN_OUT + "@", text) for text in (key, value))
    last = key.rpartition(".")[2]
    if REST.search(name.replace(TAKEN_OUT + "@", "")):
        name = f"{key.partition('.')[0]}.{TAKEN_OUT}.{last}"
    elif "://" in name and "?" in name:  # Of an address in the name: scheme, host and path.
        name = f"{name.partition('?')[0]}?{TAKEN_OUT}.{last}"
    web = re.match(r"https?://", value, re.I)
    login = "" if "://" in value else re.split(r"\s", value)[0].rpartition("@")[0]
    if not HARMLESS.fullmatch(key) or SECRET_SETTING.search(last) or value.startswith("!"):
        return name, None
    if last.lower().endswith(("hook", "pushoption")):
        return name, None
    if REST.search(bare.replace(TAKEN_OUT + "@", "")):
        return name, None
    if web and "?" in value or last.lower() in ("url", "pushurl", "remote") and (":" in login or "::" in value):
        return name, None
    return name, bare


@functools.lru_cache(None)
def own_addresses():
    """All addresses of this machine, as the system lists them."""
    found = {"0.0.0.0", "::", "::1"}
    try:
        table = Path("/proc/net/fib_trie").read_text()
        found.update(re.findall(r"\|-- ([\d.]+)\n\s+/32 host LOCAL", table))
        for line in Path("/proc/net/if_inet6").read_text().splitlines():
            found.add(socket.inet_ntop(socket.AF_INET6, bytes.fromhex(line.split()[0])))
    except (OSError, ValueError):
        pass
    return found


def named_here(host):
    """If the hosts file gives this name to an address of this machine."""
    try:
        rows = [line.partition("#")[0].lower().split() for line in Path("/etc/hosts").read_text().splitlines()]
    except OSError:
        return False
    return any(host in row[1:] and (row[0] in own_addresses() or row[0].startswith("127.")) for row in rows if row)


@functools.lru_cache(None)
def ssh_name(host):
    """The name behind an alias of ssh, None if only a program or the network could tell."""
    settings = Path.home() / ".ssh/config"
    try:
        if re.search(r"(?im)^\s*match\b.*\bexec\b", settings.read_text(errors="replace")):
            return None
        argv = ["ssh", "-G", "-F", str(settings), "-o", "CanonicalizeHostname=no", "--", host]
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
        return re.search(r"(?m)^hostname (\S+)", done.stdout)[1]
    except FileNotFoundError:
        return host  # No aliases, or no ssh.
    except (OSError, TypeError, subprocess.TimeoutExpired):
        return None


def outside_address(url):
    """If the address of a remote leads out of this machine. No network is asked: what cannot be told counts as here."""
    if "::" in url.partition("[")[0]:
        return False  # A helper program: nobody knows where it leads.
    found = re.match(r"([a-z][a-z0-9+.-]*)://(?:[^/]*@)?(\[[^]]*\]|[^/:]*)", url, re.I)
    host = found[2] if found else (re.match(r"(?:[^/:]*@)?(\[[^]]*\]|[^/:]+):", url) or ("", ""))[1]
    host = host.strip("[]").rstrip(".")
    if not host or host.startswith("-") or found and found[1].lower() == "file":
        return False
    if not found or "ssh" in found[1].lower():
        host = ssh_name(host)
    if not host:
        return False
    host = host.lower().strip("[]").rstrip(".")
    if ":" in host:  # IPv6
        try:
            host = socket.inet_ntop(socket.AF_INET6, socket.inet_pton(socket.AF_INET6, host.partition("%")[0]))
        except (OSError, ValueError):
            return False
        return host not in own_addresses()
    if re.fullmatch(r"[\d.]+|0x[\da-f.x]+", host):
        whole = re.fullmatch(r"\d+(\.\d+){3}", host)  # 127.1 and 2130706433 are addresses too.
        return bool(whole) and not host.startswith("127.") and host not in own_addresses()
    # A name of one word can be anybody, also this machine.
    here = host.split(".")[0] == socket.gethostname().lower().split(".")[0] or host.endswith(".localhost")
    return "." in host and not here and not named_here(host)


def came_from(git):
    """The addresses that this repository was cloned from and fetched from last, as Git noted them."""
    folder = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir").rstrip("\n"))
    found = set()
    for log in (folder / "logs/HEAD", *folder.glob("logs/refs/remotes/*/HEAD")):
        try:
            with log.open(errors="surrogateescape") as lines:
                found.update(re.findall(r"\tclone: from (.+)", lines.readline()))
        except OSError:
            pass
    try:
        for line in (folder / "FETCH_HEAD").read_text(errors="surrogateescape").splitlines():
            found.add(line.split("\t")[-1].rpartition(" of ")[2])
    except OSError:
        pass
    return found


def remote_refs(git):
    """{ref: commit} of the branches of remotes that lie outside of this machine. `git` gives a text."""
    names = []
    for name in git("remote").splitlines():
        try:
            # With url.X.insteadOf applied. What was pushed lies at the second kind of address.
            addresses = git("remote", "get-url", "--all", name) + git("remote", "get-url", "--push", "--all", name)
        except ValueError:
            continue
        if all(map(outside_address, addresses.splitlines())):
            names.append(f"refs/remotes/{name}/")
    refs = git("for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes").splitlines()
    refs = dict(line.split(" ") for line in refs if line.startswith(tuple(names))) if names else {}
    if refs and not all(map(outside_address, came_from(git))):
        # The branches are those of a folder here, and only the address is another one since. Nobody pushed them there,
        # unless Git noted it after the last change of the settings.
        folder = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir").rstrip("\n"))
        since = (folder / "config").stat().st_mtime_ns
        refs = {ref: oid for ref, oid in refs.items() if newer_than(folder / "logs" / ref, since)}
    return refs


def newer_than(path, since):
    try:
        return path.stat().st_mtime_ns > since
    except OSError:
        return False


def safe_setting(key, value):
    """A Git setting that runs nothing and holds no password. The others are named, not saved."""
    if not SETTING.fullmatch(key):
        return False
    if not key.lower().endswith((".url", ".pushurl", ".remote")):
        return True
    scheme, found, rest = value.partition("://")
    if value.startswith("-") or "::" in value or re.search(r"[\x00-\x1f]", value):
        return False
    if not found:
        return ":" not in value.rpartition("@")[0]  # user@host:path, or a folder
    login = rest.split("/", 1)[0].rpartition("@")[0]
    if scheme.lower() in ("http", "https"):
        return not login and "?" not in rest  # A token can stand in place of the name.
    return scheme.lower() in ("ssh", "git", "file") and ":" not in login


def screen_settings(source, entries, contents, credentials, safe):
    """Separate settings that may be restored, settings to read, comments, and further includes."""
    others, includes, withheld = [], [], 0
    defaults = {
        "core.repositoryformatversion",
        "core.filemode",
        "core.bare",
        "core.logallrefupdates",
        "extensions.objectformat",
    }
    for entry in filter(None, entries.split(b"\0")):
        key, _, value = os.fsdecode(entry).partition("\n")
        if not credentials and (key == "include.path" or key.startswith("includeif.") and key.endswith(".path")):
            try:
                target = (source.parent / Path(value).expanduser()).resolve()
            except (OSError, RuntimeError):
                pass  # A dangling include, for example an unknown home.
            else:
                includes.append(target)
        if key in defaults:
            continue
        name_kept, kept = (key, value) if credentials else kept_setting(key, value)
        if (name_kept, kept) != (key, value):
            withheld += 1
        # An address works without its login: whoever restores it has one.
        usable = value if kept == value else LOGIN.sub(r"\1", value) if kept else None
        if safe is not None and usable is not None and safe_setting(key, usable):
            safe.append([key, usable])
            if usable == value:
                continue
        others.append(os.fsencode(f"{name_kept}\n{NOT_SAVED if kept is None else kept}"))
    notes = [line for line in contents.splitlines() if line.lstrip()[:1] in (b"#", b";")]
    return others, notes, withheld, includes


def nested_includes(git, source):
    """Follow each file once. A broken repository must not supply configuration to the parser."""
    pending, seen = [source], set()
    while pending:
        path = pending.pop()
        if (identity := (path.parent.resolve(), path.resolve())) in seen or not path.is_file():
            continue
        seen.add(identity)
        rows = git(
            "/",
            "config",
            "--no-includes",
            "--file",
            str(path),
            "--type=path",
            "-z",
            "--get-regexp",
            r"^(include|includeif\..+)\.path$",
            optional=True,
        )
        for row in filter(None, rows.split(b"\0")):
            target = path.parent / os.fsdecode(row.partition(b"\n")[2])
            yield target.resolve()
            pending.append(target)


def config_sources(scan, retained, git):
    """Settings outside the repositories whose metadata was successfully collected."""
    home = scan["home"]
    yield home / ".gitconfig", home
    yield Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "git/config", home
    for row in scan["repos"]:
        repo = Path(row["path"])
        if repo in retained:
            continue
        store = repo / ".git"
        gitfile = store.is_file()
        if gitfile and not store.stat().st_size:
            continue  # Package caches use an empty .git as a boundary.
        for name in ("config", "config.worktree"):
            if gitfile:
                try:
                    location = git(repo, "rev-parse", "--path-format=absolute", "--git-path", name)
                except ValueError:
                    break  # A stale gitfile supplies no repository settings.
                source = Path(os.fsdecode(location[:-1]))
            else:
                source = (store if store.is_dir() else repo) / name
            yield source, repo


def omitted_includes(scan, git, retained):
    for source, repo in config_sources(scan, retained, git):
        if source.is_file():
            # Global settings can themselves be loose files in the survey.
            if repo == scan["home"]:
                yield source.resolve(), repo
            with source.open("rb") as stream:
                if any(line.removeprefix(b"\xef\xbb\xbf").lstrip().lower().startswith(b"[include") for line in stream):
                    yield from ((target, repo) for target in nested_includes(git, source))


def read_included_settings(path, limit):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise ValueError("included Git settings exceed the file limit or are not a regular file")
    with parent_directory(path) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            if signature(info) != signature(os.fstat(fd)):
                raise ValueError(CHANGED)
            data = stream.read(info.st_size)
            if len(data) != info.st_size or signature(info) != signature(os.fstat(fd)):
                raise ValueError(CHANGED)
    return info, data


def signature(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def parent_directory(path):
    """Keep lookup under real directories even if a directory is replaced during the read."""
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open("/", flags)
    try:
        for part in path.parent.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def below(path, root, names):
    """The first of these folders of `root` that is `path` or holds it."""
    path = str(path)
    for name in names:
        top = str(root / name)
        if path == top or path.startswith(top + "/"):
            return Path(top)
    return None


def remade(path, home):
    """AGAIN for a folder that a tool makes again from files that are saved. The file that says how has to be beside
    it. A general name, or a folder that nothing describes, can hold the only copy of something."""
    if not path.is_dir() or path.is_symlink():
        return None
    if (
        path.name in ("__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache")
        or (path.name == "node_modules" and (path.parent / "package.json").is_file())
        or (
            path.name in (".venv", "venv")
            and (path / "pyvenv.cfg").is_file()
            and any(True for name in PYTHON_PROJECT for _ in path.parent.glob(name))
        )
        or (path.name == "target" and (path.parent / "Cargo.toml").is_file())
        or any(path == home / name for name in CACHES)
    ):
        return AGAIN
    return None


def inside_remade(path, roots, home, seen={}):  # noqa: B006 - a memory of this one program
    """If the folder itself or one that holds it, up to its root, is made again by a tool."""
    key = path, tuple(roots)  # A repository inside node_modules is asked for itself: its own root ends the search.
    if key not in seen:
        seen[key] = bool(remade(path, home)) or (
            path not in roots and path != path.parent and inside_remade(path.parent, roots, home)
        )
    return seen[key]


def searched(path, roots, home):
    """If the walk looks into this folder only for repositories: a tool makes it again, or it lies in such a folder.

    The one rule for every search of a machine. A program that runs without this module takes search_source()."""
    return inside_remade(path, roots, home)


def own_work(found):
    """If a repository has something that no remote has: `found` is its row of the walk."""
    return any(found.get(key) for key in ("problem", "uncommitted", "unpushed", "stashes"))


# What package managers, shells and editors keep in ~/.local and ~/.config: their packages, state and histories, which
# they write anew. The settings, scripts and unsaved buffers of the user beside them are not here.
TOOL_HOME = (".local/state/dot-bridge", ".local/share/containers", ".local/lib/node_modules", ".local/share/uv")
TOOL_HOME += (".local/share/pipx", ".local/pipx", ".local/share/pnpm", ".local/share/virtualenv")
TOOL_HOME += (".local/share/claude/versions", ".config/uv/uv-receipt.json", ".config/htop/htoprc")
TOOL_HOME += (".config/gh/hosts.yml", ".config/gh/config.yml", ".local/state/gh", ".local/share/tmux/resurrect")
TOOL_HOME += (".config/code-server/config.yaml",)
TOOL_HOME += tuple(
    ".local/share/code-server/" + name
    for name in (
        *("extensions", "logs", "CachedExtensionVSIXs", "CachedProfilesData", "CachedData", "coder.json"),
        *("machineid", "heartbeat", "languagepacks.json", "serve-web-key-half"),
        *("User/globalStorage", "User/workspaceStorage"),
    )
)
TOOL_HOME += (".local/share/nvim/lazy", ".local/share/nvim/mason", ".local/share/nvim/rplugin.vim")
TOOL_HOME += (".config/nvim/lazy-lock.json", ".local/state/nvim/shada", ".local/state/nvim/undo")
TOOL_HOME += (".local/state/nvim/lazy", ".local/state/nvim/log", ".local/state/nvim/lsp.log")
TOOL_HOME += (
    ".local/share/fish/fish_history",
    ".local/share/fish/generated_completions",
    ".config/fish/fish_variables",
)
TOOL_HOME += (".local/state/bash/history", ".local/state/zsh/history", ".local/share/zsh/history")
# The script that pip writes for a command of a package.
PIP_LINE = re.compile(
    r"#!.*|'{3}exec' .*|' '{3}|# -\*- coding: .*|import (re|sys)|from [\w.]+ import \w+|if __name__ == ['\"]__main__['\"]:"
    r"|\s+if sys\.argv\[0\]\.endswith\(.*\):|\s+sys\.argv\[0\] = .*|\s+sys\.exit\([\w.]+\(\)\)|\s*"
)
# The files of an installer that only put ~/.local/bin into the path.
PATH_LINE = re.compile(
    r"\s*(#.*|case \":\$\{PATH\}:\" in|\*:\"\$HOME/\.local/bin\":\*\)|\*\)|;;|esac|end|export PATH=\"\$HOME/\.local/bin:\$PATH\""
    r"|if not contains \"\$HOME/\.local/bin\" \$PATH|set -x PATH \"\$HOME/\.local/bin\" \$PATH)?\s*"
)
FISH_EMPTY = re.compile(
    r"\s*if status is-interactive\s+(# Commands to run in interactive sessions can go here\s+)?end\s*"
)
NODE_UNIT = re.compile(r"cloud-agent-[0-9a-f]{12}\.service")


def tool_folder(path, home):
    """If a tool keeps this folder or file below ~/.local or ~/.config, by its place. Nothing in it is looked at."""
    if not 1 < len(path.parts) - len(home.parts) < 6:
        return False
    try:
        name = path.relative_to(home).as_posix()
    except ValueError:
        return False
    if name in TOOL_HOME or re.fullmatch(r"\.local/lib/python3[\d.]*/site-packages", name):
        return True
    return bool(re.fullmatch(r"\.local/share/gh/extensions/[^/]+", name)) and (path / "manifest.yml").is_file()


def of_a_tool(path, home):
    """If this path lies in what tool_folder names."""
    return any(tool_folder(one, home) for one in (path, *path.parents) if home in one.parents)


@functools.lru_cache(None)
def pip_files(home):
    """{file: (SHA-256 in the form of pip, size)} of what `pip install --user` put outside of its site-packages."""
    found = {}
    for record in (home / ".local/lib").glob("python3*/site-packages/*.dist-info/RECORD"):
        try:
            with record.open(errors="surrogateescape") as lines:
                for line in lines:
                    if line.startswith("../") and line.count(",") == 2:
                        name, digest, size = line.strip().split(",")
                        found[os.path.normpath(record.parent.parent / name)] = digest, size
        except OSError:
            pass
    return found


def tool_file(path, home):
    """If a tool made this file or link below ~/.local or ~/.config, by what it is. In doubt it is the user's."""
    try:
        name, info = path.relative_to(home).as_posix(), path.lstat()
        folder = name.rpartition("/")[0]
        if path.is_symlink():
            if folder == ".config/systemd/user/default.target.wants" and NODE_UNIT.fullmatch(path.name):
                return tool_file(home / ".config/systemd/user" / path.name, home)
            return folder.startswith(".local/") and of_a_tool(Path(os.path.realpath(path)), home)
        if not stat.S_ISREG(info.st_mode):
            return False
        if folder.startswith(".local/") and (made := pip_files(home).get(str(path))):
            digest, size = made
            if size != str(info.st_size):
                return False
            if info.st_size > 64 * 10**6 or not digest.startswith("sha256="):
                return True
            told = base64.urlsafe_b64encode(hashlib.sha256(path.read_bytes()).digest()).decode().rstrip("=")
            return digest == "sha256=" + told
        if folder == ".local/bin" and path.name in ("uv", "uvx"):  # Its installer notes what it has put there.
            told = json.loads((home / ".config/uv/uv-receipt.json").read_text())
            with path.open("rb") as stream:
                return path.name in told["binaries"] and stream.read(4) == b"\x7fELF"
        if folder == ".config/zsh":
            return path.name.startswith(".zcompdump") or path.name == ".zsh_history"
        if folder == ".config/configstore":
            return path.name.startswith("update-notifier-")
        if info.st_size > 8192:
            return False
        if name == ".local/share/tailscale/tailscaled.log.conf":
            return (home / ".dtn/bin/tailscale").exists() and "PrivateID" in json.loads(path.read_text())
        text, lines = "", []
        if folder in (".local/bin", ".config/git", ".config/fish", ".config/fish/conf.d", ".config/systemd/user"):
            text = path.read_text()
            lines = text.splitlines()
        if folder == ".local/bin":
            if path.name in ("env", "env.fish"):
                return all(map(PATH_LINE.fullmatch, lines))
            source = re.findall(r"(?m)^from (\w+)[\w.]* import \w+$", text)
            return (
                len(source) == 1
                and "sys.exit(" in text
                and all(map(PIP_LINE.fullmatch, lines))
                and any((home / ".local/lib").glob(f"python3*/site-packages/{source[0]}*"))
            )
        if name == ".config/git/config":
            # `gh auth setup-git` writes it. The login and the name of the user come with each login, and the same
            # settings in ~/.gitconfig do not count either. Everything else in it is a setting of the user.
            sections = re.findall(r"(?m)^\s*\[\s*([\w.-]+)", text)
            return set(map(str.lower, sections)) <= {"credential", "user", "safe"}
        if name == ".config/fish/config.fish":
            return bool(FISH_EMPTY.fullmatch(text))
        if folder == ".config/fish/conf.d":  # Of an installer: it only reads a file of its own.
            return bool(re.fullmatch(r'\s*source "\$HOME/(\.local/bin|\.cargo)/env\.fish"\s*', text))
        if folder == ".config/systemd/user" and NODE_UNIT.fullmatch(path.name):  # The enrollment in the tailnet.
            starts = re.findall(r"(?m)^\s*Exec\w+\s*=\s*(.*)$", text)
            return bool(starts) and all(re.search(r"/\.dtn/bridge\.sh(\s|\"|'|$)", line) for line in starts)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return False


def tool_source():
    """The text of tool_folder and tool_file with what they need, for the programs that look at a machine."""
    names = {"TOOL_HOME", "PIP_LINE", "PATH_LINE", "FISH_EMPTY", "NODE_UNIT"}
    names |= {"tool_folder", "of_a_tool", "pip_files", "tool_file"}
    return "import base64,functools,hashlib,json,os,re,stat\nfrom pathlib import Path\n" + source_of(names)


def search_source():
    """The text of `searched` and `own_work` with all that they need, to stand before a program for a machine."""
    names = {"AGAIN", "CACHES", "PYTHON_PROJECT", "remade", "inside_remade", "searched", "own_work"}
    names |= {"own_addresses", "named_here", "ssh_name", "outside_address", "came_from", "remote_refs", "newer_than"}
    return "import functools,os,re,socket,subprocess\nfrom pathlib import Path\n" + source_of(names)


def source_of(names):
    """The text of these functions and constants of this file."""
    import ast

    text = Path(__file__).read_text(encoding="utf-8")
    parts = []
    for node in ast.parse(text).body:
        target = getattr(node, "target", None) or (getattr(node, "targets", None) or [None])[0]
        if getattr(node, "name", None) in names or getattr(target, "id", None) in names:
            parts += ["@" + ast.unparse(mark) for mark in getattr(node, "decorator_list", ())]
            parts.append(ast.get_source_segment(text, node))
    return "\n".join(parts) + "\n"


def machine_start(scan):
    """When the lease began, in ns by the machine's own clock: the oldest file that its first start left.

    A later one, for example of a new key, would make work of the user look older than the lease. 0: not known."""
    if not scan["since"]:
        return 0
    marks = []
    leases = scan["home"] / ".local/state/dot-bridge-cloud-worker/leases"
    hosts = list(leases.glob("*/host")) or [Path("/etc/ssh/ssh_host_ed25519_key")]
    for path in [*hosts, *leases.glob("*/authorized_keys"), scan["work"] / ".dot-bridge-lease"]:
        try:
            marks.append(path.lstat().st_mtime_ns)
        except OSError:
            pass
    return min(marks, default=0)


def given_key(path):
    """If this file of ~/.ssh is what the start of a guest made: it gives the same login keys to root and this account."""
    if not path.stat().st_size:
        return True
    if path.name != "authorized_keys":
        return False
    try:
        given = subprocess.run(ROOT_KEYS, stdin=subprocess.DEVNULL, capture_output=True).stdout.splitlines()
        return all(line in given for line in path.read_bytes().splitlines() if line.strip())
    except OSError:
        return False  # Without sudo nobody can tell, so the file is named.


def installed(name):
    """If the setup of the bridge or the guest image made this file outside of the home, and nobody changed it."""
    path = name.removeprefix(TREE)
    if SETUP.fullmatch(path):
        return True
    found = CERTIFICATE.fullmatch(path)
    if not found and path != LINK or os.path.islink(name):
        return False
    try:
        with open(name, "rb") as stream:
            data = stream.read(1 << 20)
        if not found:
            return hashlib.sha256(data).hexdigest() == OURS["link"]
        digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(data.decode("ascii"))).hexdigest()
    except (OSError, ValueError):
        return False
    return digest == OURS["certificate"] and found[2] in (None, digest[-32:].upper())


def fresh_repository(folder):
    """{place: content} of what this version of Git puts into each new repository and never changes again."""
    made = folder / "fresh"
    subprocess.run(["git", "init", "-q", "--bare", str(made)], stdin=subprocess.DEVNULL, capture_output=True)
    names = [path for path in made.rglob("*") if path.is_file() and path.name not in ("HEAD", "config")]
    found = {path.relative_to(made).as_posix(): path.read_bytes() for path in names}
    shutil.rmtree(made, ignore_errors=True)
    return found


@functools.lru_cache(None)
def store_of(folder):
    """If this folder below `worktrees` or `modules` is what Git keeps there for a worktree or a submodule."""
    if (folder / "gitdir").is_file() and (folder / "commondir").is_file():
        return True
    try:
        parts = all((folder / name).exists() for name in ("HEAD", "objects", "refs"))
        return parts and "worktree = " in (folder / "config").read_text(errors="replace")
    except OSError:
        return False


@functools.lru_cache(None)
def messages(store):
    """The messages of the last commits, as the user wrote them."""
    asked = ("log", "-n", "500", "--all", "--reflog", "--format=%B%x00")
    done = subprocess.run(["git", f"--git-dir={store}", *asked], stdin=subprocess.DEVNULL, capture_output=True)
    return {message(text) for text in done.stdout.split(b"\0")}


def message(text):
    """Without what Git adds for the reader."""
    lines = re.split(rb"(?m)^# -+ >8 -+$", text)[0].splitlines()
    return b"\n".join(line.rstrip() for line in lines if not line.startswith(b"#")).strip()


def made_by_git(scan, path, base=None):
    """If Git made this file for a repository without a work folder, or in the folder `base` that it keeps for one: by
    its place, its name, its kind and, where people use such names too, its content. All else that lies there is the
    user's, for example app/logs/run.txt."""
    base = base or next((top for top in path.parents if top in scan["bares"]), None)
    if not base:
        return False
    parts = path.relative_to(base).parts
    while parts[0] in ("worktrees", "modules"):
        depth = next((n for n in range(2, len(parts)) if store_of(base.joinpath(*parts[:n]))), 0)
        if not depth:
            return False
        base, parts = base.joinpath(*parts[:depth]), parts[depth:]
    name = "/".join(parts)
    if scan["fresh"] is None:
        scan["fresh"] = fresh_repository(scan["stage"])
    try:
        if not os.path.lexists(path):
            return bool(GIT_MOVES.fullmatch(name))  # It was there a moment ago.
        if path.is_symlink() or not path.is_file():
            return (
                parts[0] == "hooks" and len(parts) == 2 and path.is_symlink() and not name.endswith(".sample")
            )  # Kept with the other hooks.
        if name in scan["fresh"]:
            expected = scan["fresh"][name]
            with path.open("rb") as stream:
                return stream.read(len(expected) + 1) == expected
        if name.endswith("_EDITMSG") or name in ("MERGE_MSG", "SQUASH_MSG"):
            # A commit that a hook refused leaves its message here only.
            text = message(path.read_bytes())
            return not text or text in messages(base)
        if name in ("objects/maintenance.lock", "objects/schedule.lock"):
            with path.open("rb") as stream:
                return bool(re.fullmatch(rb"(pid )?\d*\n?", stream.read(100)))
        if GIT_PASSING.fullmatch(name) and not name.startswith("refs/"):
            return True
        if name.endswith(".sample") or not GIT_FORM.fullmatch(name):
            return False
        if name == "info/refs":
            with path.open("rb") as stream:
                return all(
                    re.fullmatch(rb"[0-9a-f]{40}([0-9a-f]{24})?\trefs/[^\s]+\n", line)
                    for line in iter(lambda: stream.readline(4096), b"")
                )
        if parts[0] not in ("refs", "logs") and not name.endswith("HEAD"):
            return True
        with path.open("rb") as stream:
            line = stream.read(100)
        return not line or bool(GIT_LINE.match(line))
    except OSError:
        return False


# Cargo also creates clones with libgit2, whose stock files differ from git init.
LIBGIT2_TEMPLATES = {
    "info/exclude": (
        b"# File patterns to ignore; see `git help ignore` for more information.\n"
        b"# Lines that start with '#' are comments.\n"
    ),
    "hooks/README.sample": b"#!/bin/sh\n#\n# Place appropriately\n",
}


def private_file(scan, store):
    """If the user keeps anything in the folder of Git of a clone that would else be left out."""
    for folder, names, files in os.walk(store):
        place = Path(folder)
        if place.parent.name == "objects" and re.fullmatch("[0-9a-f]{2}", place.name):
            continue
        for name in [*files, *(name for name in names if (place / name).is_symlink())]:
            path = place / name
            if expected := LIBGIT2_TEMPLATES.get(path.relative_to(store).as_posix()):
                if not path.is_symlink() and path.is_file():
                    with path.open("rb") as stream:
                        if stream.read(len(expected) + 1) == expected:
                            continue
            hook = place == store / "hooks" and not name.endswith(".sample")
            if hook or not made_by_git(scan, place / name, store):
                return True
    return False


def job_files():
    """What the running jobs of this lease have open for writing: that they write on is no reason to keep the machine."""
    found = set()
    for process in Path("/proc").glob("[0-9]*"):
        try:
            if b"DOT_BRIDGE_JOB=" in (process / "environ").read_bytes():
                for item in (process / "fd").iterdir():
                    flags = re.search(r"flags:\s*(\d+)", (process / "fdinfo" / item.name).read_text())
                    if flags and int(flags[1], 8) & os.O_ACCMODE:
                        found.add(os.readlink(item))
        except OSError:
            continue
    return sorted(name for name in found if name.startswith("/"))


def beside_roots(scan):
    """(places that are only named, folders for temporary files, which are saved)."""
    places = json.loads(sys.argv[6]) if len(sys.argv) > 6 else [] if len(sys.argv) > 4 else None
    if places is None:
        known = {*SYSTEM.split(), scan["work"].name}
        places = [*PLACES, *(str(top) for top in Path("/").iterdir() if top.is_dir() and top.name not in known)]
    places = [Path(place) for place in places if not os.path.islink(place)]
    return [p for p in places if p.name != "tmp"], [p for p in places if p.name == "tmp"]


def stopped(home):
    """How many containers wait. Their files end with the machine, and only their user knows if that matters."""
    rows = []
    for tool, there in (("docker", os.path.exists(DOCKER)), ("podman", (home / CONTAINERS).is_dir())):
        if there and shutil.which(tool):
            argv = [tool, "ps", "-aq", "--filter", "status=exited", "--filter", "status=created"]
            try:
                done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if count := len(done.stdout.split()) if done.returncode == 0 else 0:
                rows.append(dict(path=f"{count} stopped {tool} containers", reason="never saved", partial=False))
    return rows


def newer(scan, places, since, *tests):
    """The command that finds files of these places which changed after a moment."""
    # find takes the name as a pattern: data* would hide data-of-last-week.
    names = [re.sub(r"([*?\[\]\\])", r"\\\1", str(top)) for top in (*scan["roots"], *scan["extra"])]
    pruned = [part for name in names for part in ("-path", name, "-prune", "-o")]
    when = f"@{since // 10**9}.{since % 10**9:09d}"
    return [*scan["sudo"], "find", *map(str, places), *pruned, "!", "-type", "d", "-newerct", when, *tests]


def outside(scan, places, start, until):
    """Rows for files that a user made beside the saved folders since the start of the lease. They are never saved."""
    root = scan["sudo"]
    rows, last = {}, min(until, time.monotonic() + 30)
    for place in map(str, places):
        if not os.path.isdir(place):
            continue
        argv = [*newer(scan, [place], start), "-printf", "%s %p\\0"]
        try:
            left = max(1, last - time.monotonic())
            done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=left)
        except (OSError, subprocess.TimeoutExpired):
            rows[place, "could not be read"] = [True, []]
            continue
        if done.returncode and root:  # Without sudo the user has nothing in a folder that he cannot read.
            rows[place, "could not be read"] = [True, []]
        for entry in filter(None, done.stdout.split(b"\0")):
            size, _, name = os.fsdecode(entry).partition(" ")
            first = name[len(place) :].lstrip("/").split("/")[0]
            ours = installed(name)
            row = rows.setdefault((place + "/" + first, "platform state" if ours else OUTSIDE), [False, []])
            row[0] = row[0] or not ours and int(size) > 0
            row[1].append((name, int(size)))
    out = []
    for (path, reason), (partial, files) in rows.items():
        if 0 < len(files) <= 10:  # A few files are named, more are summed by their folder.
            out += [
                dict(path=name, reason=reason, partial=partial and size > 0, files=1, bytes=size)
                for name, size in files
            ]
        else:
            total = sum(size for _, size in files)
            out.append(dict(path=path, reason=reason, partial=partial, files=len(files), bytes=total))
    return out


def inside(path, places):
    return next((place for place in places if path == place or place in path.parents), None)


def dependency_children(folder, device, root_names):
    """Return ordinary subdirectories. A link, repository marker, mount or read error needs the full survey."""
    children = []
    try:
        with os.scandir(folder) as contents:
            for item in contents:
                if item.name in (".git", "HEAD") or item.is_symlink():
                    return None
                if item.is_dir(follow_symlinks=False) and item.path not in root_names:
                    if item.stat(follow_symlinks=False).st_dev != device:
                        return None
                    children.append(item.path)
    except OSError:
        return None
    return sorted(children)


def extra_root(scan, path):
    """The closest previously followed link target containing this path."""
    extra = scan["extra"]
    return path if path in extra else next((parent for parent in path.parents if parent in extra), None)


def secret_path(scan, path):
    """If a part of a path has the name of a credential, below the folder that the save begins with."""
    if path in scan.get("included_settings", ()):
        return True
    if inside(path, scan["closed"]):
        return True  # The link that led here has the name of a credential.
    root = inside(path, (scan["home"] / JOBS, *scan["roots"], *scan["temporary"]))
    # What a link leads to is judged by its whole path: nobody chose a folder there as one to be saved.
    parts = path.relative_to(root).parts if root else path.parts
    if root == scan["home"] / JOBS:
        parts = parts[1:]  # The name of a job says nothing about its files.
    text = "/" + "/".join(parts).lower()
    known = ("/.docker/config.json", "/.config/gh/hosts.yml", "/.claude.json")
    if not scan["credentials"] and (text.endswith(known) or "/gcloud/" in text or "/.azure/" in text):
        return True
    return any(scan["secret"](part) for part in parts)


def runtime(scan, path):
    """(the exact path that holds it, why) for state of the bridge or the platform."""
    home, work, shm = scan["home"], scan["work"], scan["shm"]
    if top := below(path, home, RUNTIME) or below(path, work, RUNTIME_WORK):
        return top, "platform state"
    if path.parent == shm and re.fullmatch(r"libpod_(rootless_)?lock(_\d+)?", path.name):
        return path, "platform state"
    desktop = shm / "codex-orbit-desktop"
    if (path == desktop or desktop in path.parents) and desktop.is_dir():
        return desktop, "platform state"
    if (temp := inside(path, scan["temporary"])) and path != temp:
        if TEMPORARY.fullmatch(path.relative_to(temp).parts[0]):
            return temp / path.relative_to(temp).parts[0], LEFT
    return None


def verdict(scan, path, info, repo=False):
    """The one rule for every path of the machine: (SAVE, NAME or IGNORE, the reason, the path that the receipt names).

    What is new or changed is the user's and is saved. NAME needs a decision: the machine stays. IGNORE needs none, and
    each reason of it is here. `repo`: Git told about this file, so only its name and its kind count."""
    home, mode = scan["home"], info.st_mode if info else 0
    if not repo and (found := runtime(scan, path)):
        return IGNORE, found[1], found[0]
    if output := inside(path, scan["declared"]):
        return IGNORE, "declared output", output
    if stat.S_ISDIR(mode):
        return (IGNORE, AGAIN, path) if remade(path, home) else (SAVE, None, path)
    if stat.S_ISSOCK(mode) or stat.S_ISFIFO(mode):
        return IGNORE, "special file", path  # It has no content.
    if info and not stat.S_ISREG(mode) and not stat.S_ISLNK(mode):
        return NAME, "special file", path
    if info and not repo:
        temp = inside(path, scan["temporary"])
        if info.st_ctime_ns <= scan["start"] and (top := temp or below(path, home, BROUGHT) or extra_root(scan, path)):
            return IGNORE, BROUGHT_BY, top
        if top := below(path, home, CARGO_LOCKS):
            return IGNORE, AGAIN, top
        if temp and not info.st_size and path.suffix in (".lock", ".lck", ".pid"):
            return IGNORE, LEFT, temp
        if temp and info.st_uid != os.getuid():
            return NAME if info.st_size else IGNORE, OUTSIDE, path
        if path.parent == home / ".ssh" and stat.S_ISREG(mode) and given_key(path):
            return IGNORE, "platform state", path
    return (NAME, "credential", path) if secret_path(scan, path) else (SAVE, None, path)


def own_repository(scan, found, path, store):
    """If a repository in a folder that is left out has anything that its tool or its remote cannot give again."""
    home = scan["home"]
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
