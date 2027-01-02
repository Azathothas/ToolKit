# SPDX-License-Identifier: 0BSD
"""Install a release beside the active uv tool and publish it through the stable entry points."""

import errno
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from functools import partial
from contextlib import contextmanager, nullcontext, redirect_stdout
from http.client import HTTPException
from pathlib import Path

from .windows_console import BACKGROUND
from . import __version__, release_archive
from .release_archive import release_metadata
from .distribution import verify_tool
from .errors import BridgeError, redact_text
from .fileio import atomic_write_text, read_shared, read_shared_bytes
from .profiles import resolve_profile
from .registry import process as bridge_env
from .release_layout import (
    TAG,
    VERSIONS,
    install_root,
    public_launcher,
    publication_anchor,
    reader,
    selected,
    protect_scheduled_checks,
)
from .runtime_env import private_codex
from .status import gateway_lease_active, lease_active
from .upgrade_install import (
    EARLIER,
    NAMES,
    check_handles,
    check_windows_target,
    owner_names,
    process_users,
    remove_environment,
    remove_tree,
    replacement_stage,
    retirement_due,
    store,
)

REPO = "https://github.com/Azathothas/ToolKit"
API = "https://api.github.com/repos/Azathothas/ToolKit/releases"
# An earlier release does not know leased machines: it renews none and copies no outputs.
MACHINES_SINCE = (0, 2, 0)
# An earlier release takes a machine from before a replacement for one that its owner keeps, and renews it for ever.
KEPT_SINCE = (0, 2, 2)
# The installation below reads each command line with the word "update" itself. An earlier one refuses commands
# that it does not know, such as "configuration update", before the selected release sees them.
FORWARDS_SINCE = (0, 2, 0)
LAUNCHERS = NAMES | {name.removesuffix(".exe") for name in NAMES}


# Published once and taken back. Git still lists the tag and cannot say so.
WITHDRAWN = {"dot-bridge-v0.2.3"}


# The label of the release page. The notes of a release can hold the word, but the site strips such an element there.
PAGE_LABEL = re.compile(rb'<span[^>]*\bclass="Label\b[^"]*"[^>]*>\s*(?:Pre-release|Draft)\s*</span>')


def page_state(tag):
    """What the public page says of a tag: released, withdrawn, or only tagged. It has no hourly limit."""
    with release_archive.open_release(f"{REPO}/releases/tag/{tag}", timeout=20) as response:
        page = response.read(8 * 1024**2)
    if PAGE_LABEL.search(page):
        return "withdrawn"
    released, tagged = b"released this" in page, b"tagged this" in page
    if released == tagged:
        raise ValueError("The release page has another form.")
    return "released" if released else "tagged"


def newest_by_page(tags):
    # The page is made for people. Trust its silence only while it still marks a release that we know as withdrawn.
    if not all(page_state(tag) == "withdrawn" for tag in WITHDRAWN):
        raise ValueError("The release page has another form.")
    return next((tag for tag in sorted(tags, key=number, reverse=True) if page_state(tag) == "released"), None)


def release_by_git(pin, refusal):
    """The release API has an hourly limit for an address. The list of refs has none, and needs no Git program."""
    try:
        refs = release_archive.git_reply(release_archive.REPOSITORY + "/info/refs?service=git-upload-pack", 8 * 1024**2)
    except (ValueError, HTTPException, OSError):
        raise ValueError(f"Cannot confirm a published stable release. {refusal}") from None
    tags = {t.decode("ascii") for t in re.findall(rb" refs/tags/(dot-bridge-v[0-9]+\.[0-9]+\.[0-9]+)\n", refs)}
    tags -= WITHDRAWN
    if pin in tags:
        # The name is the choice of the user. Its commit and files are verified as with the API.
        print(
            f"The release API did not answer. Git confirms the tag {pin}, but cannot tell a withdrawn release.",
            file=sys.stderr,
        )
        return pin
    if pin:
        why = "It was withdrawn." if pin in WITHDRAWN else "Git does not list this tag."
        raise ValueError(f"Cannot confirm a published stable release {pin}. {why} {refusal}")
    way = ""
    if tags:
        try:
            tag = newest_by_page(tags)
        except (ValueError, HTTPException, OSError):
            tag = None
        if tag:
            print(f"The release API did not answer. The public release pages name {tag} as the newest.", file=sys.stderr)
            return tag
        tag = max(tags, key=number)
        way = (
            f" Or go on without the API: Git lists {tag} as the newest. If {REPO}/releases/tag/{tag} does not call it a "
            f"pre-release, run dot_bridge update --to {tag}."
        )
    raise ValueError(f"Cannot confirm a published stable release. {refusal}{way}")


def release(pin):
    if pin and not TAG.fullmatch(pin):
        raise ValueError("--to requires a stable dot-bridge-vX.Y.Z tag")
    page = 1
    tags = []
    while True:
        url = f"{API}/tags/{pin}" if pin else f"{API}?per_page=100&page={page}"
        try:
            rows = release_metadata(url)
        except release_archive.ReleaseUnavailable as exc:
            return release_by_git(pin, exc)
        rows = [rows] if pin else rows
        if not isinstance(rows, list):
            raise ValueError("Invalid release list. Check access to the release site, then retry.")
        for row in rows:
            if (
                not isinstance(row, dict)
                or not isinstance(tag := row.get("tag_name"), str)
                or not all(isinstance(row.get(key), bool) for key in ("draft", "prerelease"))
            ):
                raise ValueError("Invalid release record. Check access to the release site, then retry.")
            if TAG.fullmatch(tag) and not row["draft"] and not row["prerelease"] and (not pin or tag == pin):
                tags.append(tag)
        if pin or len(rows) < 100:
            break
        page += 1
    if not tags:
        raise ValueError("No matching published stable bridge release.")
    return max(tags, key=number)


def find_uv():
    """uv from PATH, or the private copy that install.sh or install.ps1 fetched."""
    if found := shutil.which("uv"):
        return found
    try:
        private = private_codex().with_name("uv.exe" if os.name == "nt" else "uv")
    except KeyError:
        return None
    return str(private) if private.is_file() else None


def command_line(args):
    words = list(map(str, args))
    if os.name == "nt":
        return "& " + " ".join("'" + word.replace("'", "''") + "'" for word in words)
    return shlex.join(words)


# Every option of `dot_bridge update`. A retry that loses one does something else than the person asked for.
UPDATE_OPTIONS = {
    "cg_config": "--config",
    "profile": "--profile",
    "codex_home": "--codex-home",
    "address_family": "--address-family",
    "log_level": "--log-level",
    "diagnostic_log_file": "--log-file",
    "base_url": "--base-url",
    "asb_url": "--asb-url",
    "allow_cross_profile": "--allow-cross-profile",
    "allow_direct_refresh": "--allow-direct-refresh",
    "to": "--to",
    "keep_gateways": "--keep-gateways",
    "dry_run": "--dry-run",
    "unattended": "--unattended",
    "yes": "--yes",
    "force": "--force",
    "as_json": "--json",
}


def repeat_command(args, **changes):
    """The update command with each option that it was given. Only the named changes differ."""
    given = {**vars(args), **changes}
    words = ["dot_bridge", "update"]
    for name, option in UPDATE_OPTIONS.items():
        value = given.get(name)
        if value is True:
            words.append(option)
        elif value is not None and value is not False:
            words += [option, str(value)]
    if os.name == "nt":
        return " ".join(
            word if re.fullmatch(r"[\w.:/\\=+-]+", word) else "'" + word.replace("'", "''") + "'" for word in words
        )
    return shlex.join(words)


def gateway_info(home, launcher):
    from .gateway import _activity, _probe, _read_record, _reusable_token

    root = home / ".dot_bridge"
    if not gateway_lease_active(root):
        return {"running": False}
    row = _read_record(root / "managed.json")
    owned = row.get("install_launcher") == str(launcher)
    proof = _probe(row["port"], _reusable_token(root / "managed-token.txt"), row["instance"])
    return dict(
        running=True,
        owned=owned,
        port=row["port"],
        install_launcher=row.get("install_launcher"),
        healthy=bool(proof),
        instance=row["instance"],
        pid=row.get("pid"),
        running_version=proof.get("code_version", row.get("code_version"))
        if isinstance(proof, dict)
        else row.get("code_version"),
        **_activity(proof),
    )


def gateway_matches(running, version, python):
    """Older gateways report only a release number. Compare the code fingerprint when one is available."""
    if not running:
        return False
    number, suffix, _ = running.partition("+")
    if number != version or not suffix:
        return running == version
    if not Path(python).is_file():
        return False  # A preview can precede the download.
    probe = "from dot_bridge import gateway; print(getattr(gateway, '_code_version', lambda: '')())"
    return subprocess.check_output([python, "-IB", "-c", probe], text=True, timeout=30, **BACKGROUND).strip() == running


def gateway_plan(home, row, tag, candidate):
    from .gateway import _saved_settings, _wired

    if not row["running"]:
        return "keep_stopped", "The gateway is stopped and will stay stopped."
    keep = f"The gateway will keep running {row.get('running_version') or 'its current version'}"
    if not row.get("owned"):
        return "keep_running", keep + " because this installation cannot verify ownership."
    if row.get("healthy") and gateway_matches(row.get("running_version"), TAG.fullmatch(tag)[1], candidate):
        return "keep_running", keep + " because it already runs the target version."
    if candidate.is_file() and not guarded_start_available(candidate):
        return "keep_running", keep + " because the target release requires a manual start."
    recheck = (
        " The updater checks again when you apply. It will restart this gateway automatically "
        "if it is healthy, pinned and idle for five seconds."
    )
    if not row.get("healthy") or row.get("in_flight") is None or row.get("idle_seconds") is None:
        return "restart_if_idle", "Gateway activity is unverified." + recheck
    if row["in_flight"]:
        return "restart_if_idle", "The gateway has requests in flight." + recheck
    if row["idle_seconds"] < 5:
        return "restart_if_idle", "The gateway has been idle for less than five seconds." + recheck
    port = row["port"]
    if _saved_settings(home).get("port") != port or not _wired(home, port):
        return "keep_running", keep + " because the profile is no longer pinned to this gateway."
    message = (
        f"The gateway on port {port} will be restarted automatically by the updater "
        "if it is still owned, pinned and idle for five seconds when you apply."
    )
    if not candidate.is_file():
        message += " The downloaded release must also support a guarded start."
    return "restart_automatically", message


def gateway_preview(home, row, tag, candidate):
    return gateway_plan(home, row, tag, candidate)[1]


def busy_workers(home):
    root = home / ".dot_bridge"
    for path in (root / "agents").glob("*.json"):
        row = json.loads(read_shared_bytes(path))
        if row.get("status") in ("queued", "running", "stopping"):
            owner = row.get("owner", "")
            if not re.fullmatch("[a-f0-9]{32}", owner) or lease_active(path.parent / (owner + ".owner")):
                return True
    from .worker_plane import WorkerRegistry

    directory = root / "workers"
    for row in WorkerRegistry(directory).load(repair=False).values():
        if row.get("status") in ("starting", "running", "active"):
            owner = row.get("owner") or ""
            if not re.fullmatch("[a-f0-9]{32}", owner) or lease_active(directory / (owner + ".owner")):
                return True
    return False


def python_for(root):
    return root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def clients(python, homes, launcher, args, apply=False, documents=None):
    params = dict(
        homes=list(map(str, homes)),
        launcher=str(launcher),
        apply=apply,
        force=args.force,
        unattended=args.unattended,
        to=getattr(args, "to", None),
    )
    result = subprocess.run(
        [python, "-IB", Path(__file__).with_name("update_clients.py")],
        input=json.dumps(dict(params, documents=documents)),
        text=True,
        capture_output=True,
        **BACKGROUND,
    )
    from .settings_text import REWRITE_NOTICE

    for line in (result.stderr or "").splitlines():
        if line.startswith(REWRITE_NOTICE):
            print(line, file=sys.stderr)
    if result.returncode:
        raise ValueError(result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "Client repair failed.")
    return json.loads(result.stdout)


def serve_gateways(python, homes):
    """Running foreground gateways whose start line the selected release would refuse. Nothing is changed."""
    code = (
        "import json, sys; from dot_bridge import __version__; from dot_bridge import gateway_lines as lines; "
        "rows = getattr(lines, 'start_lines', lines.check)(sys.argv[1:]); "
        "print(json.dumps(dict(version=__version__, gateways=rows, notes=lines.advice(rows))))"
    )
    try:
        done = subprocess.run(
            [python, "-IB", "-c", code, *homes], capture_output=True, text=True, timeout=120, **BACKGROUND
        )
        if done.returncode == 0:
            return json.loads(done.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass  # This look never fails an update.
    from .gateway_lines import advice, start_lines

    rows = start_lines(homes)  # The other release is older and has no such look. This one says what it knows itself.
    return dict(version=__version__, gateways=rows, notes=advice(rows))


def _path_program(names):
    cwd = Path.cwd().resolve()
    for entry in os.get_exec_path():
        directory = Path(entry)
        if not directory.is_absolute():
            continue
        directory = directory.resolve()
        if directory == cwd:
            continue
        for name in names:
            candidate = directory / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                target = candidate.resolve()
                if target.parent != cwd:
                    return str(candidate)
    return None


def path_launcher():
    names = ["dot_bridge"]
    if os.name == "nt":
        suffixes = [s.lower() for s in bridge_env.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")]
        names = ["dot_bridge" + s for s in suffixes if s in (".com", ".exe", ".bat", ".cmd")]
        names.append("dot_bridge.ps1")
    return _path_program(names)


def launcher_info(launcher, timeout=30):
    argv = [launcher, "version", "--json"]
    if os.name == "nt" and Path(launcher).suffix.lower() == ".ps1":
        shell = _path_program(["pwsh.exe", "powershell.exe"])
        if not shell:
            raise ValueError("PowerShell is required to verify the PATH wrapper.")
        argv = [shell, "-NoProfile", "-NonInteractive", "-File", *argv]
    # 30 s as in 0.1.15: a fresh launcher can take seconds on a cold start (rev-h10 Minor 1).
    info = json.loads(subprocess.check_output(argv, encoding="utf-8", timeout=timeout, shell=False, **BACKGROUND))
    if not isinstance(info, dict):
        raise ValueError(f"{launcher} returned an invalid version report.")
    return info


def verify(launcher, tag):
    row = launcher_info(launcher)
    if row["version"] != TAG.fullmatch(tag)[1]:
        raise ValueError(f"{launcher} reports {row['version']}, expected {tag}.")


@contextmanager
def public_writer(bins):
    """Serialize the CLI switch with both bootstrap install and uninstall on Windows."""
    if os.name != "nt":
        yield
        return
    import msvcrt

    with (bins / ".dot-bridge-public.lock").open("a+b") as lock:
        lock.seek(0x40000000)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
            raise BlockingIOError("Another installer or update runs. Retry after it finishes.") from exc
        yield


@contextmanager
def writer(root, *, wait=False, diagnose=True):
    anchor = publication_anchor(root) if os.name == "posix" else root
    with _receipt_writer(anchor, wait, diagnose):
        if root == anchor:
            yield
        else:
            # Earlier released updaters lock the receipt of whichever environment starts them.
            with _receipt_writer(root, wait, diagnose):
                yield


@contextmanager
def _receipt_writer(root, wait, diagnose):
    # An OS lock on an existing file survives neither a crash nor normal process exit.
    with (root / "uv-receipt.toml").open("rb") as receipt:
        try:
            if os.name == "nt":
                import msvcrt

                receipt.seek(0x40000000)
                while True:
                    try:
                        msvcrt.locking(receipt.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as exc:
                        if not wait or exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                            raise
            else:
                import fcntl

                fcntl.flock(receipt, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
            if not diagnose:
                raise BlockingIOError from exc
            from .lock_holder import refusal

            raise BlockingIOError(f"Another update of this installation runs. {refusal(receipt.name)}") from exc
        if not os.path.samestat(os.fstat(receipt.fileno()), (root / "uv-receipt.toml").stat()):
            raise ValueError("The installation changed while waiting for its writer lock. Retry the update.")
        yield


def clean(versions, *, keep=None):
    if versions.resolve() != versions.parent.resolve() / VERSIONS:
        raise ValueError(f"Refusing linked version directory {versions}")
    active = selected(versions)
    if os.name == "posix":
        from . import posix_install

        posix_install.collect_versions(versions)
    for path in versions.iterdir():
        if re.fullmatch(r"\.(current|previous)\.[\w-]+\.tmp", path.name):
            path.unlink(missing_ok=True)
            continue
        if path.name == active or not TAG.fullmatch(path.name.removesuffix(".retired")):
            continue
        if path.resolve().parent != versions.resolve() or path.is_symlink():
            raise ValueError(f"Unexpected linked release directory {path}")
        if (
            os.name == "posix"
            and not path.name.endswith(".retired")
            and (posix_install.stage_marker(path) is not None or posix_install.unmarked_version(path))
        ):
            continue
        if not path.name.endswith(".retired") and not (path / "lease").is_file():
            # Before the lease exists the installer has created at most its intent marker.
            (path / "installing").unlink(missing_ok=True)
            path.rmdir()
            continue
        if path.name == keep and not (path / "installing").exists():
            continue  # The writer is about to verify and select this cached release.
        retired = path.with_suffix(path.suffix + ".retired") if not path.name.endswith(".retired") else path
        try:
            if path == retired or (path / "installing").exists() or retirement_due(path / "inactive-since"):
                if process_users(path):
                    continue
                check_handles(path)
            else:
                continue
            if os.name == "nt":
                original = retired.with_name(retired.name.removesuffix(".retired"))
                if original.name == active or (path == retired and original.exists()):
                    continue
                if retired.exists() and process_users(retired):
                    continue
                remove_environment(original, retired)
                continue
            if path != retired:
                if os.name == "posix" and (path / "lease").exists():
                    import fcntl

                    with (path / "lease").open("rb") as lease:
                        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        path.rename(retired)
                else:
                    path.rename(retired)
            for child in retired.iterdir():
                if child.name == "lease":
                    continue
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            (retired / "lease").unlink(missing_ok=True)
            retired.rmdir()
        except OSError:
            continue  # A reader still uses this version. Retry at the next update.


def point(versions, tag):
    if tag:
        if not TAG.fullmatch(tag):
            raise ValueError("Invalid rollback tag.")
        (versions / tag / "inactive-since").unlink(missing_ok=True)
        atomic_write_text(versions / "current", tag)
    else:
        (versions / "current").unlink(missing_ok=True)


def recover(versions, *, retry=None, keep=None):
    idle_at = 0.0
    journal = versions / "previous"
    pending = {}
    if journal.exists():
        raw = read_shared(journal)
        record = json.loads(raw) if raw.startswith("{") else {"selection": raw or None, "stops": {}}
        tag = record["selection"]
        point(versions, tag)
        root = versions.parent
        for name, instance in list(record["stops"].items()):
            home = Path(name)
            launcher = public_launcher(root)
            prefix = [launcher, "--codex-home", home, "gateway"]
            try:
                status = gateway_info(home, launcher)
                python = python_for(versions / tag / "tools/dot-bridge" if tag else root)
                if not status["running"]:
                    if not home.is_dir() or busy_workers(home) or not guarded_start_available(python):
                        raise ValueError("Review the profile before restarting its gateway.")
                    start_checked(python, home)
                    status = gateway_info(home, launcher)
                    # A retry must not trip its own idle guard immediately after restoring a stopped gateway.
                    # The actual stop still checks ownership, current activity and the instance under its lock.
                    idle = status.get("idle_seconds")
                    if retry and status.get("in_flight") == 0 and idle is not None and idle < 5:
                        idle_at = max(idle_at, time.monotonic() + 5 - idle)
                if not status.get("owned") or not status.get("healthy"):
                    raise ValueError("Gateway ownership or health could not be verified.")
                if status.get("instance") != instance and not gateway_matches(
                    status.get("running_version"), record.get("version"), python
                ):
                    # The update may have ended after starting the target but before committing. An explicit
                    # retry can keep that healthy process. Keep its rollback entry until the switch commits.
                    running = status.get("running_version") or ""
                    if retry and "+" in running and gateway_matches(running, *retry):
                        continue
                    raise ValueError("A different gateway is running.")
            except (BridgeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                pending[name] = dict(
                    restart_pending=True,
                    reason=str(exc),
                    command=command_line([*prefix, "stop", "--if-idle", "5"]),
                    then=command_line([*prefix, "start"]),
                )
            else:
                del record["stops"][name]
                atomic_write_text(journal, json.dumps(record))
        if not record["stops"]:
            journal.unlink()
    clean(versions, keep=keep)
    if not pending and idle_at and (delay := idle_at - time.monotonic()) > 0:
        time.sleep(delay)
    return pending


def check_windows_locks(prefix):
    """Check sharing without renaming any live package. A later opener still uses the old version safely."""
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
    for directory in ("Lib", "Scripts"):
        for path in (prefix / directory).rglob("*"):
            handle = create(str(path), 0x10000, 7, None, 3, 0x02000000, None)
            if handle == wintypes.HANDLE(-1).value:
                code = ctypes.get_last_error()
                if code in (2, 3):
                    continue
                raise OSError(code, "Close clients using this installation before updating", str(path))
            kernel.CloseHandle(wintypes.HANDLE(handle))


def archive_url(revision):
    return f"{REPO}/archive/{revision}.zip#subdirectory=scripts/dot_bridge"


def pinned_archive(tag):
    if not TAG.fullmatch(tag):
        raise ValueError("Invalid release tag.")
    return release_archive.resolve_archive(tag, read=release_metadata)


def install_version(folder, command):
    # Resolve only when downloading. Keep the exact source in the update report and reuse it for publication.
    tree = None
    if command and command[-1] == archive_url(folder.name):
        command[-1], tree = pinned_archive(folder.name)
    if os.name == "posix":
        from .posix_install import owned_directory, owner_file

        with owned_directory(folder):
            evidence = _populate_release(folder, command, tree)
            owner_file(folder).unlink()  # The complete release retains the inside name of the same lease.
            return evidence
    check_windows_target(folder / "tools/dot-bridge")
    folder.mkdir()
    return _populate_release(folder, command, tree)


def _installer_lines(stream):
    from .errors import _PEM_BEGIN_RE, _PEM_END_RE

    inside_key = False
    for raw in stream:
        line = raw.decode("utf-8", errors="replace")
        if inside_key:
            end = _PEM_END_RE.search(line)
            if not end:
                continue
            line = line[end.end() :]
            inside_key = False
        for begin in _PEM_BEGIN_RE.finditer(line):
            if not _PEM_END_RE.search(line, begin.end()):
                inside_key = True
                break
        yield redact_text(line).rstrip("\r\n") + "\n"


def release_wheel_cache():
    if os.name == "nt":
        return Path(bridge_env.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "DotBridge/wheels"
    return Path(bridge_env.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "dot-bridge/wheels"


def _populate_release(folder, command, tree=None):
    (folder / "installing").touch()
    if os.name != "posix":
        (folder / "lease").touch()
    # uv can outlive a killed updater. Its open lease keeps recovery from removing the
    # destination while uv can still create files there, even when uv runs outside that tree.
    evidence = None
    with reader(folder) as lease:
        if tree:
            source = command[-1]
            verified = release_archive.prepared_wheel(command[0], source, tree, release_wheel_cache(), folder.name)
            # uv records its input. Keep a copy with the installed generation so clearing a cache cannot break its receipt.
            inputs = folder / "w"
            inputs.mkdir()
            wheel = inputs / verified.name
            shutil.copyfile(verified, wheel)
            evidence = {"url": source, "git_tree": tree.removeprefix("tree-"), "wheel": str(wheel)}
            try:
                checksum = (verified.parent / "archive.sha256").read_text(encoding="ascii")
            except FileNotFoundError:
                pass  # An existing verified wheel may predate the separate archive digest.
            else:
                if not re.fullmatch("[a-f0-9]{64}", checksum):
                    raise ValueError("Invalid cached archive checksum. Remove the cached build and retry.")
                evidence["sha256"] = checksum
            atomic_write_text(folder / "archive.json", json.dumps({"url": source, "tree": tree}))
            command = [*command[:-1], str(wheel)]
        if os.name == "nt":
            import msvcrt

            handle = msvcrt.get_osfhandle(lease.fileno())
            os.set_handle_inheritable(handle, True)
            options = {"startupinfo": subprocess.STARTUPINFO(lpAttributeList={"handle_list": [handle]})}
        else:
            options = {"pass_fds": (lease.fileno(),)}
        environment = bridge_env.copy()
        environment.update(UV_TOOL_DIR=str(folder / "tools"), UV_TOOL_BIN_DIR=str(folder / "bin"))
        environment["PATH"] = os.pathsep.join([*os.get_exec_path(environment), str(folder / "bin")])
        installer = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=environment, **options, **BACKGROUND
        )
    with installer:
        try:
            detail = ""
            for line in _installer_lines(installer.stdout):
                sys.stderr.write(line)
                detail = (detail + line)[-4096:]
            code = installer.wait()
        except BaseException:
            installer.kill()
            raise
        if code:
            raise ValueError(f"uv install failed (exit {code}). {detail.strip()} Check the installer error and retry.")
    # Detached gateway interpreters also retain their version after the public launcher exits.
    python = python_for(folder / "tools/dot-bridge")
    site = Path(
        # A path can have letters that the code page of Windows does not know.
        subprocess.check_output(
            [python, "-X", "utf8", "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            encoding="utf-8",
            **BACKGROUND,
        ).strip()
    )
    (site / "_dot_bridge_version_lease.pth").write_text(
        f"import sys; sys._dot_bridge_lease=open({str(folder / 'lease')!r},'rb')"
        + ("; import fcntl; fcntl.flock(sys._dot_bridge_lease,fcntl.LOCK_SH)" if os.name == "posix" else "")
        + "\n",
        encoding="utf-8",
    )
    (folder / "installing").unlink()
    return evidence


def guarded_start_available(python):
    probe = (
        "import inspect; from dot_bridge.gateway import manage; "
        "print('maintenance' in inspect.signature(manage).parameters)"
    )
    return subprocess.check_output([python, "-IB", "-c", probe], text=True, timeout=30, **BACKGROUND).strip() == "True"


def start_checked(python, home):
    script = (
        "import sys; from pathlib import Path; from dot_bridge.gateway import manage; "
        "r=manage(Path(sys.argv[1]),'start',maintenance='start',environ={}); sys.exit(0 if r.get('healthy') else 1)"
    )
    subprocess.run([python, "-IB", "-c", script, home], check=True, capture_output=True, timeout=90, **BACKGROUND)


def maintenance(home, launcher, previous, tag, *, python=None, stopped=None):
    from .gateway import manage

    prefix = [str(launcher), "--codex-home", str(home)]
    start = command_line([*prefix, "gateway", "start"])
    command = command_line([*prefix, "gateway", "stop", "--if-idle", "5"])
    if not previous["running"]:
        return previous
    if not previous["owned"]:
        return dict(
            previous,
            restart_pending=False,
            reason="This installation does not own the gateway. Use its owning installation for maintenance.",
        )
    if previous["healthy"] and gateway_matches(
        previous.get("running_version"), TAG.fullmatch(tag)[1], python or sys.executable
    ):
        return previous
    if python and not guarded_start_available(python):
        return dict(previous, restart_pending=True, command=command, then=start, reason="target requires manual start")
    if stopped is not None:
        stopped(home, previous["instance"])  # Durable intent before the external stop.
    stop = manage(home, "stop", if_idle=5, maintenance="stop", expected_instance=previous["instance"])
    if not stop.get("stopped"):
        return dict(previous, **stop, restart_pending=True, command=command, then=start)
    # The user chose this release, also when it is an older one.
    (Path(home) / ".dot_bridge" / "gateway-release.json").unlink(missing_ok=True)
    start_checked(python or sys.executable, home)
    health = gateway_info(home, launcher)
    if not health.get("healthy") or not health.get("owned"):
        raise ValueError(f"Gateway health verification failed. Retry {start}")
    return health


def base_version(root, launcher):
    """Read the base version and its optional development commit from the verified installation."""
    from .distribution import build_commit

    pending = os.name == "nt" and publication_under_way(root)
    if root == Path(sys.prefix):
        try:
            verify_tool(str(root), str(launcher.parent), **({"allow_pending": True} if pending else {}))
        except SystemExit as exc:
            raise ValueError(str(exc)) from exc
        return __version__, build_commit()
    # A newer selected release can drive the update. Verify the permanent public launchers
    # with the original environment's interpreter, even when switching back to that version.
    code = (
        "import json, sys; from dot_bridge import __version__, distribution; "
        f"distribution.verify_tool(*sys.argv[1:]{', allow_pending=True' if pending else ''}); "
        "print(json.dumps([__version__, getattr(distribution, 'build_commit', lambda: None)()]))"
    )
    return tuple(
        json.loads(subprocess.check_output([python_for(root), "-IB", "-c", code, root, launcher.parent], **BACKGROUND))
    )


def number(tag):
    return tuple(map(int, TAG.fullmatch(tag)[1].split(".")))


def needs_first_publication(base_tag, tag):
    base, target = number(base_tag), number(tag)
    # Configuration forwarding, updater reachability across pins, then windowless gateway tasks.
    return any(base < boundary <= target for boundary in (FORWARDS_SINCE, (0, 2, 2), (0, 2, 4)))


def replacement_command(tag):
    if os.name == "nt":
        url = f"https://raw.githubusercontent.com/Azathothas/ToolKit/{tag}/scripts/dot_bridge/install.ps1"
        return (
            f"irm {url} -OutFile dot-bridge-install.ps1; "
            f"powershell.exe -NoProfile -ExecutionPolicy Bypass -File ./dot-bridge-install.ps1 -Ref {tag}"
        )
    return command_line(
        [
            *(find_uv() or "uv", "tool", "install", "--reinstall", "--python", "3.13"),
            archive_url(tag),
        ]
    )


def old_base(base_tag, tag):
    """What an installation from before 0.2.0 refuses below a newer release, and the one command that replaces it."""
    base, target = number(base_tag), number(tag)
    problems = []
    if base < FORWARDS_SINCE <= target:
        problems.append("It refuses `dot_bridge configuration update` and `configuration pool update` as unknown.")
    if (0, 1, 14) <= base <= (0, 1, 17) and target != base:
        problems.append(
            "Its `gateway autostart check` can start the first installation's gateway at logon or on the timer."
        )
    if not problems:
        return None
    return {
        "version": TAG.fullmatch(base_tag)[1],
        "problem": (
            f"The first installation is still {TAG.fullmatch(base_tag)[1]}. "
            + " ".join(problems)
            + " To replace it manually, close its clients and run this command."
        ),
        "command": replacement_command(tag),
    }


def replace_first(root, launcher, uv, tag, source=None):
    from . import upgrade_install
    from .release_layout import GENERATION

    if not uv:
        raise ValueError("The verified release is selected but uv could not be located.")
    bins = launcher.parent
    tree = None
    if not source or source == archive_url(tag):
        try:
            record = json.loads(read_shared(root / VERSIONS / tag / "archive.json"))
            source, tree = record["url"], record["tree"]
            if not re.fullmatch(
                re.escape(REPO) + r"/archive/[a-f0-9]{40}\.zip#subdirectory=scripts/dot_bridge", source
            ) or not re.fullmatch(r"tree-[0-9a-f]{40}", tree):
                raise ValueError("Invalid cached release identity. Inspect the installed release before retrying.")
        except FileNotFoundError:
            source, tree = pinned_archive(tag)
    elif match := re.fullmatch(
        re.escape(REPO) + r"/archive/([a-f0-9]{40})\.zip#subdirectory=scripts/dot_bridge", source
    ):
        source, tree = release_archive.resolve_archive(match[1], read=release_metadata)
    if tree:
        source = str(release_archive.prepared_wheel(uv, source, tree, release_wheel_cache(), tag))
    if os.name == "nt":
        anchor = root
        if len(root.parents) > 2 and GENERATION.fullmatch(root.parts[-3]):
            tools = Path(subprocess.check_output([uv, "tool", "dir"], text=True, **BACKGROUND).strip())
            anchor = tools.resolve() / "dot-bridge"
        data = bridge_env.get("LOCALAPPDATA")
        if (
            not data
            or anchor.name != "dot-bridge"
            or (upgrade_install.publishing_build(anchor) or upgrade_install.current(anchor)[1]) != root
        ):
            raise ValueError("The selected tool directory does not identify the first installation.")
        with redirect_stdout(sys.stderr):
            upgrade_install.main(
                uv, anchor.parent, bins, source, data, tag, expected=root, environment=bridge_env.copy()
            )
    else:

        def verify_candidate(candidate, private):
            version = upgrade_install.bind_candidate(candidate, private, bins, source)
            if tag != "dot-bridge-v" + version:
                raise ValueError("Installed version differs from the requested tag.")

        upgrade_install.replace_posix(
            root,
            bins,
            partial(upgrade_install.install_candidate, uv, source, environment=bridge_env.copy()),
            verify_candidate,
        )


def publication_error(tag, exc, retry):
    return (
        f"{tag} is selected. First installation replacement failed ({exc}). After correcting the problem, run {retry}"
    )


def installed_base_tag(root):
    pattern = "Lib/site-packages" if os.name == "nt" else "lib/python*/site-packages"
    paths = list(root.glob(f"{pattern}/dot_bridge-*.dist-info"))
    if len(paths) == 1:
        tag = "dot-bridge-v" + paths[0].name.removeprefix("dot_bridge-").removesuffix(".dist-info")
        if TAG.fullmatch(tag):
            return tag
    return None


def old_base_advice():
    root = install_root()
    if root != Path(sys.prefix) and (base := installed_base_tag(root)):
        try:
            state = json.loads(read_shared(root / VERSIONS / "first-publication.json"))
        except FileNotFoundError:
            state = {}
        if state.get("tag") == "dot-bridge-v" + __version__:
            if state.get("status") == "manual":
                return state["message"]
            if state.get("status") == "pending":
                return None  # Doctor reports the pending replacement as an issue.
        if row := old_base(base, f"dot-bridge-v{__version__}"):
            return f"{row['problem']} {row['command']}"
    return None


def start_first_publication():
    from .upgrade_install import start_detached

    start_detached(
        [sys.executable, "-IB", "-c", "from dot_bridge.updater import finish_first_update; finish_first_update()"],
        install_root().parent,
    )


def resume_first_publication(state):
    try:
        start_first_publication()
    except OSError as exc:
        return dict(
            state,
            message=f"Could not start the replacement helper ({exc}). Retry dot_bridge update --to {state['tag']}",
        )
    return dict(
        state,
        message=(
            "The first installation will be replaced automatically if this update completes. "
            "The older updater may still suggest a manual installation. Check progress with dot_bridge version --json."
        ),
    )


def released_writer_active(root):
    try:
        with writer(root, diagnose=False):
            return False
    except BlockingIOError:
        return True


def verify_released_base(root, base):
    version, _ = base_version(root, public_launcher(root))
    if base != "dot-bridge-v" + version:
        raise ValueError("The first installation changed during verification. Repeat the update.")


def prepare_first_checks(root):
    """The released updater verifies its private candidate under the writer lock before publishing the pointer."""
    base = installed_base_tag(root)
    if base and (0, 1, 14) <= number(base) <= (0, 1, 17) and released_writer_active(root):
        verify_released_base(root, base)
        protect_scheduled_checks(root)


def released_update_probe(root):
    """Released updaters verify the public version while holding the switch journal and writer lock.
    Queue the replacement then; the helper can only commit after that updater commits and releases its lock.
    """
    versions = root / VERSIONS
    intent = versions / "first-publication.json"
    tag = "dot-bridge-v" + __version__
    if Path(sys.prefix) != versions / tag / "tools/dot-bridge" or selected(versions) != tag:
        return None
    problem = None
    try:
        state = json.loads(read_shared(intent))
        if not isinstance(state, dict) or state.get("status") not in ("manual", "pending"):
            raise ValueError("Incomplete first installation record")
    except FileNotFoundError:
        pass
    except (ValueError, OSError) as exc:
        problem = dict(
            tag=tag,
            status="manual",
            message=f"Cannot read the replacement record ({exc}). Retry dot_bridge update --to {tag}",
        )
    else:
        if state.get("tag") == tag:
            return resume_first_publication(state) if state["status"] == "pending" else state
    journal = versions / "previous"
    try:
        record = read_shared(journal)
    except FileNotFoundError:
        return problem
    if not record.startswith("{"):
        return problem
    base = installed_base_tag(root)
    if not base or not needs_first_publication(base, tag):
        return None
    # 0.2.2 and 0.2.3 set True even when they skipped their own base.
    # New writers identify the target they handle. Older bases already cross the 0.2.2 boundary.
    publisher = json.loads(record).get("publishes_first")
    if publisher and (publisher == tag or number(base) < (0, 2, 2)):
        return None
    if not released_writer_active(root):
        return None  # An abandoned journal belongs to rollback.
    verify_released_base(root, base)
    if (0, 1, 14) <= number(base) <= (0, 1, 17):
        protect_scheduled_checks(root)
    state = {"tag": tag, "status": "pending"}
    atomic_write_text(intent, json.dumps(state))
    result = resume_first_publication(state)
    # Released updaters parse the version on stdout and leave stderr visible to the caller.
    print(result["message"], file=sys.stderr)
    return result


def publication_under_way(root):
    """The replacement of `root` has its verified files. Its own helper or the next public command finishes it."""
    stage = replacement_stage(root)
    try:
        plan = json.loads(read_shared_bytes(stage / "plan.json"))
    except FileNotFoundError:
        return False
    return bool(plan.get("finish")) and (stage / "publishing").exists()


def finish_first_update():
    from filelock import FileLock, Timeout
    from .upgrade_install import PublicationDeferred

    root = install_root()
    versions = root / VERSIONS
    intent = versions / "first-publication.json"
    tag = "dot-bridge-v" + __version__
    if Path(sys.prefix) != versions / tag / "tools/dot-bridge":
        return
    try:
        with FileLock(str(root / ".bridge-first-publication.lock"), timeout=0), writer(root, wait=True):
            if not intent.is_file():
                return
            state = json.loads(read_shared(intent))
            if state.get("tag") != tag or state.get("status") != "pending":
                return
            if (versions / "previous").exists() or selected(versions) != tag:
                intent.unlink()
                return
            if publication_under_way(root) or install_root() != root:
                intent.unlink()  # A repeated update has done this work, or its installer will finish it.
                return
            launcher = public_launcher(root)
            base = installed_base_tag(root)
            if not base or not needs_first_publication(base, tag):
                intent.unlink()
                return
            try:
                version, _ = base_version(root, launcher)
                if base != "dot-bridge-v" + version:
                    raise ValueError("The first installation changed.")
                replace_first(root, launcher, find_uv(), tag)
            except PublicationDeferred:
                pass  # The installer's own durable transaction now owns completion.
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                state.update(
                    status="manual",
                    message=publication_error(tag, exc, f"dot_bridge update --to {tag}"),
                )
                atomic_write_text(intent, json.dumps(state))
                return
            intent.unlink()
    except Timeout:
        return  # Another helper is already waiting for this switch.


def profile_folders(ctx):
    return sorted({ctx.codex_home, *(r.codex_home for r in ctx.discovered)})


def client_homes(ctx):
    return [p for p in profile_folders(ctx) if p.is_dir()]


def older_processes(tools):
    """The processes that started from this uv tool before its present installation, by process ID."""
    import psutil

    marks = [Path(sys.prefix) / "uv-receipt.toml", tools / ".dot-bridge-active"]
    since = max(p.stat().st_mtime for p in marks if p.is_file())
    places = {tools / "dot-bridge", *tools.glob(EARLIER + "*"), store(tools / "dot-bridge")} - {tools}
    found = {}
    for proc in psutil.process_iter(["exe", "cmdline", "create_time"], ad_value=None):
        words = [proc.info["exe"], *(proc.info["cmdline"] or [])[:1]]
        if (proc.info["create_time"] or since) < since and any(
            word and Path(word).is_relative_to(place) for word in words for place in places
        ):
            found[proc.pid] = proc
    return found


def older_images_line(home, launcher):
    """The published images of this profile that hold the guest files of an earlier version, in one line, or None."""
    from .compute_guest_bake import older_images, older_images_text
    from .owned_compute import _display_command

    try:
        found = older_images(home)
    except (BridgeError, OSError, ValueError, LookupError, TypeError):
        return None
    if not found:
        return None
    argv = [launcher, "--codex-home", home, "configuration", "update", "--compute-configuration"]
    return older_images_text(found, lambda name: _display_command([*map(str, argv), name])["action"])


def old_kernels_line(home):
    from .compute_guest import old_kernels

    try:
        return old_kernels(home)
    except (BridgeError, OSError, ValueError, LookupError, TypeError):
        return None


def leftovers(tools, launcher):
    """Print what an installer leaves to the user. It stops nothing and changes nothing.

    That is a gateway or a client that still runs the previous version, and older skills beside the default home."""
    import psutil

    from .gateway import _code_version
    from .update_clients import repair

    try:
        launcher = Path(launcher)
        homes = client_homes(resolve_profile(require_existing_codex_home=False))
        found = older_processes(Path(tools))
        gateways, clients_ = set(homes), {}
        for proc in found.values():
            words = proc.info["cmdline"] or []
            if "--codex-home" in words and any("dot_bridge.gateway" in word for word in words):
                gateways.add(Path(words[words.index("--codex-home") + 1]))
                continue
            if "dot_bridge.compute_maintenance" in words:
                print(f"The lease timer (process {proc.pid}) starts its new version by itself within a minute.")
                continue
            try:
                parent = proc.parent()
                while parent and (parent.pid in found or parent.name() in LAUNCHERS):
                    proc, parent = parent, parent.parent()
                clients_[proc.pid] = f", started by {parent.name()} (process {parent.pid})," if parent else ""
            except psutil.Error:
                continue
        from .gateway_lines import advice, foreground_versions, older_gateways, start_lines

        managed = {str(home): gateway_info(home, launcher) for home in sorted(gateways)}
        foreground = foreground_versions(homes, managed, __version__)
        for row in foreground:
            clients_.pop(row["pid"], None)
        for home, row in managed.items():
            if row["running"] and row.get("owned", True) and row["running_version"] != _code_version():
                version = (row["running_version"] or "an unknown version").partition("+")[0]
                prefix = [launcher, "--codex-home", home, "gateway"]
                where = f" on port {row['port']} (process {row['pid']})" if row.get("pid") else ""
                print(f"The gateway of {home}{where} still runs {version}. Restart it when no work is open:")
                print(command_line([*prefix, "stop"]))
                print(command_line([*prefix, "start"]))
        for line in advice(start_lines(homes) + older_gateways({}, foreground, __version__)):
            print(line)
        for pid, origin in clients_.items():
            print(f"dot_bridge process {pid}{origin} still runs the previous version. Close and reopen that program.")
        for home in homes:
            for text in (old_kernels_line(home), older_images_line(home, launcher)):
                if text:
                    print(text)
        rows = repair(list(map(str, homes)), str(launcher), apply=False, force=False, unattended=False)
        if any(doc["status"] == "stale" for row in rows.values() for doc in (row.get("documents") or {}).values()):
            print("Other profiles or Claude Code still have older skills. Run this once:")
            print(command_line([launcher, "update", "--to", f"dot-bridge-v{__version__}"]))
    except Exception as exc:  # The installation is complete, so this check must not look like its failure.
        print(f"Could not check what still uses the previous version: {exc}")


@contextmanager
def preview_folder():
    """A temporary place for the release that a preview reads. What cannot be deleted never fails the preview."""
    with release_archive.scratch_folder("dot-bridge-preview-") as folder:
        try:
            yield folder
        finally:
            for path in folder.iterdir():
                try:
                    # uv links the files to its cache, and a running gateway can have loaded one through another name.
                    if path.is_dir():
                        remove_tree(path)
                except OSError:
                    pass


def left_behind(tag, homes, launcher):
    """The leased machines that the release `tag` would leave without anybody, each with the command that ends it."""
    from .compute_session import alias_of, valid_alias
    from .env_access import Environments

    if number(tag) >= MACHINES_SINCE:
        return [], []
    found, guests = [], []
    for home in homes:
        errors, rows = {}, {}
        try:
            rows = Environments(home, None, None).records(errors=errors)
        except BridgeError as exc:
            errors["the list of all leases"] = exc.code
        if errors:  # Each of them can be a machine that this step would leave alone.
            look = command_line([launcher, "--codex-home", home, "compute", "list"])
            raise ValueError(
                f"{tag} does not know leased machines, and records of this computer cannot be read: "
                f"{', '.join(sorted(errors))}. Nothing was changed. Look at them first: {look}"
            )
        for handle, row in rows.items():
            if isinstance(row.get("compute"), dict) and not row.get("reservation_released"):
                alias = alias_of(row["compute"])
                name = alias if valid_alias(alias) else handle
                if "guest_options" in row["compute"] and row.get("last_phase") != "deleted":
                    guests.append({"name": name, "home": str(home), "kit": "incompatible"})
                end = command_line([launcher, "--codex-home", home, "compute", "down", name])
                found.append({"name": name, "home": str(home), "end": end})
    return found, guests


def guests_after_downgrade(tag, homes, launcher, *, previous, development, initial=None):
    """Read local receipts. The two releases before beta.31 accept the same whole guest kits."""
    from .compute_guest import known_kits
    from .compute_session import alias_of, valid_alias
    from .env_access import Environments

    target = number(tag)
    if target > number(previous) or (tag == previous and not development):
        return []
    if not MACHINES_SINCE <= target <= (0, 2, 2):
        return []
    # These releases know this kit and the ones before it, including the lease-specific recipe.
    last_known = "e0e55406060d05e4a6411d4bc44004cb2ea703909ad1a716358a76aac8ee4984"  # PinnedSha256
    if target == MACHINES_SINCE:
        last_known = "139a00beeac4f0a99bf4712d59beb48d8210e3ba5d021b92079e95abf0efc184"  # PinnedSha256
    found = []
    for home in homes:
        errors = {}
        look = command_line([launcher, "--codex-home", home, "compute", "list"])
        try:
            if initial is not None and home in initial:
                rows, errors = initial[home]
            else:
                rows = Environments(home, None, None).records(errors=errors)
            for handle, row in rows.items():
                member = row.get("compute")
                if not isinstance(member, dict) or "guest_options" not in member:
                    continue
                if row.get("reservation_released") or row.get("last_phase") == "deleted":
                    continue
                digest = member.get("guest_kit")
                kits = known_kits(member)
                if digest in kits[kits.index(last_known) :]:
                    continue
                alias = alias_of(member)
                state = "incompatible" if digest in kits else "unconfirmed"
                found.append({"name": alias if valid_alias(alias) else handle, "home": str(home), "kit": state})
        except (BridgeError, AttributeError, TypeError) as exc:
            raise ValueError(f"Could not check the guest records before selecting {tag}. Run {look}") from exc
        if errors:
            raise ValueError(f"Could not read all guest records before selecting {tag}. Run {look}")
    return found


def renewed_for_ever(tag, homes, launcher, initial):
    """The machines from before a replacement that the timer of `tag` would never let end, with both ways out."""
    from .compute_lifecycle import utc
    from .env_access import Environments

    version = number(tag)
    if not MACHINES_SINCE <= version < (0, 2, 3):
        return []
    found = []
    for home in homes:
        try:  # Nobody renews a record that cannot be read, so it holds nothing back here.
            errors = {}
            rows = Environments(home, None, None).records(errors=errors)
            initial[home] = rows, errors
        except BridgeError:
            continue
        for handle, row in rows.items():
            member = row.get("compute")
            if not isinstance(member, dict) or row.get("state") != "running" or not member.get("replacement_old"):
                continue
            guard = (member.get("keep") or {}).get("replacement_guard")
            if guard and (version < KEPT_SINCE or str(guard).startswith("v2-")):
                name = member.get("alias") or handle
                compute = [launcher, "--codex-home", home, "compute"]
                ends = utc(member["grant"]) if member.get("grant") else None
                ways = dict(
                    end=command_line([*compute, "down", name]), let_end=command_line([*compute, "keep", name, "--off"])
                )
                found.append({"name": name, "home": str(home), "ends_at": ends, **ways})
    return found


REPLACEMENT_WAIT_S = 120
HELPER_START_S = 10


def replacement_runs(root):
    """Whether the helper of an update still replaces the first installation `root`, or was queued just now.

    Until it ends, the public commands and the receipt can belong to different installations."""
    from filelock import FileLock, Timeout

    intent = root / VERSIONS / "first-publication.json"
    try:
        queued = time.time() - intent.stat().st_mtime
        if json.loads(read_shared(intent)).get("status") != "pending":
            return False
    except (OSError, ValueError, AttributeError):
        return False
    if 0 <= queued < HELPER_START_S:
        return True  # Do not try its lock yet: the helper gives up if it finds the lock taken.
    try:
        with FileLock(str(root / ".bridge-first-publication.lock"), timeout=0):
            return False
    except Timeout:
        return True


def settled_root(retry):
    """The first installation, after an earlier update has finished replacing it in the background."""
    before = install_root()  # The selection moves on before the helper has ended.
    if not replacement_runs(before):
        return before
    if os.name == "nt":
        from .upgrade_install import publishing_build

        if verified := publishing_build(before):
            return verified  # The bootstrap plan now owns publication, even if the first helper has not exited.
        raise ValueError(still_replacing(retry))
    print(
        f"Waiting up to {REPLACEMENT_WAIT_S} s for the previous update, which still replaces the first installation.",
        file=sys.stderr,
        flush=True,
    )
    until = time.monotonic() + REPLACEMENT_WAIT_S
    while time.monotonic() < until:
        time.sleep(0.25)
        if not replacement_runs(before):
            return install_root()
    raise ValueError(still_replacing(retry))


def still_replacing(retry, owners=()):
    if owners:
        return (
            "The previous update cannot finish while older dot_bridge programs run, started by "
            f"{', '.join(owners)}. Nothing was changed. Close them, wait a minute, then repeat: {retry}"
        )
    return (
        "The previous update still replaces the first installation in the background, and that needs this command to "
        f"end. Nothing was changed. Repeat it in a minute: {retry}"
    )


def blocking_owners(root):
    """The programs that hold a launcher which the replacement needs, by the name that a person knows."""
    try:
        blocked = json.loads(read_shared_bytes(replacement_stage(root) / "pending.json"))["blocked"]
        return owner_names({pid for owners in blocked.values() for pid in owners})
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return []


def pending_launchers(root):
    stage = replacement_stage(root)
    try:
        plan = json.loads(read_shared_bytes(stage / "plan.json"))
        if not plan.get("finish") or not (stage / "publishing").is_file():
            return []
        from . import upgrade_install

        if blocked := upgrade_install.pending_holders(stage, read_shared_bytes):
            return sorted(blocked)
        # A cut can leave the verified plan without its advisory holder snapshot.
        _, bins = json.loads(read_shared_bytes(stage / "owner.json"))
        aside = upgrade_install.aside_dir(Path(bins), plan["new"])
        return sorted(name for name in NAMES if (aside / ("new-" + name)).is_file())
    except FileNotFoundError:
        return []  # The helper may have just finished.


def publication_preview(blocked, bins, tag, *, install=None):
    from .upgrade_install import holders, owner_counts

    launchers = {}
    details = []
    for name in blocked:
        counts = owner_counts(holders(bins / name))
        launchers[name] = counts
        programs = ", ".join(f"{app} ({count})" for app, count in counts.items())
        details.append(f"{name}: {programs or 'no holder identified'}")
    waiting = "; ".join(details)
    if tag is None:
        message = (
            f"The launcher replacement of an earlier update is waiting for {waiting}. Close those programs when ready."
        )
    elif install is None:
        message = (
            f"{TAG.fullmatch(tag)[1]} is selected. Launcher replacement is waiting for {waiting}. "
            "Close those programs when ready. Replacement finishes automatically. "
            "New commands use the selected release now. Open programs keep running."
        )
    else:
        action = "install and select" if install else "select"
        message = (
            f"The update would {action} {tag}. Launcher replacement will finish automatically. Waiting for {waiting}."
        )
    return {"status": "publication_deferred", "launchers": launchers, "message": message}


def update_release(args, *, ask=None):
    report = _update_release(args, ask=ask)
    report.setdefault("guest_kits", [])
    report["finished"] = (
        "path_version" in report and "error" not in report and report.get("status") != "publication_deferred"
    )
    return report


def _update_release(args, *, ask=None):
    if args.to is not None and not TAG.fullmatch(args.to):
        # A retry without the tag would go to the newest release, and that can be the other direction.
        error = "--to requires a stable dot-bridge-vX.Y.Z tag"
        full = "dot-bridge-v" + args.to.removeprefix("v")
        if TAG.fullmatch(full):
            return {"retry": repeat_command(args, to=full), "error": f"{error}. The full tag is {full}."}
        return {"error": f"{error}. Nothing was changed."}
    report = {"retry": repeat_command(args)}
    keep_gateways = getattr(args, "keep_gateways", False)

    def check_recovery(versions):
        if keep_gateways and (versions / "previous").exists():
            previous = read_shared(versions / "previous")
            if previous.startswith("{") and json.loads(previous).get("stops"):
                raise ValueError(
                    "An interrupted gateway restart needs recovery, and --keep-gateways prevents it. "
                    f"Leave that option out once: {repeat_command(args, keep_gateways=False)}"
                )

    try:
        root = settled_root(report["retry"])
        try:
            with (root / "uv-receipt.toml").open("rb") as stream:
                requirements = tomllib.load(stream).get("tool", {}).get("requirements", [])
        except FileNotFoundError:
            return dict(
                status="unsupported_installation",
                error=(
                    "This installation has no uv tool receipt. Update it with its original installer (pip, pipx or checkout)."
                ),
            )
        if any(r.get("name") == "dot-bridge" and r.get("editable") for r in requirements if isinstance(r, dict)):
            return dict(
                status="unsupported_installation",
                error="This tool runs an editable checkout. Update its source checkout.",
            )
        if os.name == "posix":
            from . import posix_install

            if advice := posix_install.staging_advice(root):
                report["installation_advisories"] = advice
        try:
            tag = release(args.to)
        except (ValueError, OSError) as exc:
            # What holds the launchers is known without the release site, which can refuse for an hour.
            if args.dry_run and os.name == "nt" and (held := pending_launchers(root)):
                report["publication"] = publication_preview(held, public_launcher(root).parent, None)
            if not isinstance(exc, (urllib.error.URLError, TimeoutError)):
                raise
            return dict(
                report, error=f"Could not check the release. No changes made. Check access to the release site. ({exc})"
            )
        check_recovery(root / VERSIONS)
        launcher = public_launcher(root)
        try:
            version, base_commit = base_version(root, launcher)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            if not publication_under_way(root):
                raise
            # Some public launchers are new already and others are still in use, so they fit no installation.
            raise ValueError(still_replacing(report["retry"], blocking_owners(root))) from exc
        base_tag = "dot-bridge-v" + version
        if os.name == "posix" and needs_first_publication(base_tag, tag):
            from .upgrade_install import posix_publication_directory

            try:
                posix_publication_directory(root)
            except ValueError as exc:
                return dict(status="unsupported_installation", error=str(exc))
        on_path = path_launcher()
        if not on_path:
            raise ValueError(f"Put {launcher.parent} first on PATH and retry.")
        if not os.path.samefile(on_path, launcher):
            with writer(root) if args.dry_run else nullcontext():
                if args.dry_run and any(
                    (root / VERSIONS / name).exists() for name in ("previous", "first-publication.json")
                ):
                    raise ValueError(
                        f"Checking the PATH wrapper {on_path} can resume the interrupted update. "
                        f"Put {launcher.parent} first on PATH and rerun the preview."
                    )
                # An ordinary version query also retires expired releases unless a writer holds the receipt.
                identity = launcher_info(on_path).get("launcher")
            if not identity or Path(identity).resolve() != launcher.resolve():
                raise ValueError(f"Put {launcher.parent} first on PATH and retry.")
            report["path_wrapper"] = str(on_path)
        ctx = resolve_profile(
            codex_home=args.codex_home,
            profile=args.profile,
            config_path=args.cg_config,
            require_existing_codex_home=False,
        )
        checked_homes = profile_folders(ctx)
        versions = root / VERSIONS
        if versions.resolve() != root.resolve() / VERSIONS:
            raise ValueError(f"Refusing linked version directory {versions}")
        active = selected(versions)
        target = None if tag == base_tag and not base_commit else tag
        folder = versions / tag
        if os.name == "posix" and target and target != active and posix_install.unmarked_version(folder):
            raise ValueError(posix_install.removal_advice(folder))
        if target and folder.is_symlink():
            raise ValueError(f"Unexpected linked release directory {folder}")
        needs_install = (
            target is not None
            and target != active
            and (not (folder / "lease").is_file() or (folder / "installing").exists())
        )
        if len(root.parts) > 3 and root.parts[-3].startswith(EARLIER):
            # A running installation cannot move its own folder.
            report["install_folder"] = (
                "uv tool list fails while dot_bridge is in the uv tools folder. Close its clients and "
                "run install.ps1 once to move it."
            )
        if needs_install and os.name == "nt":
            check_windows_target(folder / "tools/dot-bridge")
        uv = find_uv()
        command = [
            uv or "uv",
            "tool",
            "install",
            "--python",
            "3.13",
            archive_url(tag),
        ]
        report.update(
            tag=tag,
            launcher=str(launcher),
            install=command,
            install_required=needs_install,
            tool_dir=str(folder / "tools" if target else root.parent),
            bin_dir=str(folder / "bin" if target else launcher.parent),
            previous_version=active or base_tag,
            mode="dry_run" if args.dry_run else "apply",
        )
        preserve_gateways = keep_gateways
        blocked = pending_launchers(root) if os.name == "nt" else []
        if blocked:
            preserve_gateways = True
            report["gateway_policy"] = (
                "Running gateways keep their current versions while launcher replacement is pending."
            )
            if args.dry_run:
                report["publication"] = publication_preview(blocked, launcher.parent, tag, install=needs_install)
        if target and (row := old_base(base_tag, tag)):
            report["old_base"] = row
        if target and needs_first_publication(base_tag, tag):
            report["first_installation"] = {
                "status": "planned",
                "version": version,
                "target": tag,
                "message": "The update will replace the first installation while its open programs keep running.",
            }
        machines, unsupported_guests = left_behind(tag, checked_homes, launcher)
        if unsupported_guests:
            report["guest_kits"] = unsupported_guests
        if machines:
            report["leased_machines"] = machines
            names = ", ".join(row["name"] for row in machines)
            text = (
                f"{tag} does not know leased machines. After the next restart of this computer nobody renews {names} "
                "and nobody copies the outputs, so they end within about 6 hours and their files are lost."
            )
            report["warning"] = text
            if not args.dry_run and not (ask and ask(f"{text} Go back all the same?")):
                raise ValueError(f"{text} Nothing was changed. End them first: {'; '.join(m['end'] for m in machines)}")
        confirmations = []
        # Both warnings describe one snapshot. The check before publication must read fresh records.
        initial = {}
        if kept := renewed_for_ever(tag, checked_homes, launcher, initial):
            report["kept_machines"] = kept
            names = ", ".join(row["name"] + (f" (ends {row['ends_at']})" if row["ends_at"] else "") for row in kept)
            text = (
                f"{tag} does not know machines from before a replacement. Its timer renews them again and again, and "
                f"they cost until somebody ends them: {names}."
            )
            report["warning"] = text
            confirmations.append(
                (
                    f"{text} Go back all the same?",
                    f"{text} Nothing was changed. End each one now: {'; '.join(m['end'] for m in kept)}. "
                    f"Or let it run to its end without a renewal: {'; '.join(m['let_end'] for m in kept)}",
                )
            )
        other_warning = report.get("warning")

        def scan_guests(snapshot=None):
            return guests_after_downgrade(
                tag,
                checked_homes,
                launcher,
                previous=active or base_tag,
                development=not active and base_commit,
                initial=snapshot,
            )

        def guest_confirmation(guests):
            report["guest_kits"] = guests
            names = ", ".join(row["name"] + " (" + row["kit"] + ")" for row in guests)
            restore = command_line([launcher, "update", "--to", "dot-bridge-v" + __version__])
            text = (
                f"Guest kits in local profile records before switching to {tag}: {names}. "
                "This target cannot check, repair or restart a guest with an incompatible kit. "
                "An unconfirmed kit may also need the newer version. "
                f"To return to the release that made this check, run {restore}."
            )
            report["warning"] = " ".join(filter(None, (other_warning, text)))
            return (
                f"{text} Switch anyway?",
                f"{text} The version was not switched. To accept this warning, repeat with --yes.",
            )

        guests = scan_guests(initial)
        initial.clear()
        if guests:
            confirmation = guest_confirmation(guests)
            if not getattr(args, "yes", False):
                confirmations.append(confirmation)

        def recheck_guests():
            nonlocal guests
            current = scan_guests()
            if current == guests:
                return
            if current:
                question, refusal = guest_confirmation(current)
                if any(row not in guests for row in current) and not getattr(args, "yes", False):
                    if not (ask and ask(question)):
                        raise ValueError(refusal)
            else:
                report.pop("guest_kits", None)
                report.pop("warning", None)
                if other_warning:
                    report["warning"] = other_warning
            guests = current

        if not args.dry_run:
            for question, refusal in confirmations:
                if not (ask and ask(question)):
                    raise ValueError(refusal)
        homes = client_homes(ctx)
        if not uv and needs_install:
            raise ValueError("The update needs uv. Install it from https://docs.astral.sh/uv/, then retry.")

        if versions.is_dir():
            report["cleanup_at_start"] = [
                {
                    "path": str(p),
                    "age_seconds": max(0, int(time.time() - p.stat().st_mtime)),
                    "reason": "interrupted switch" if p.name == "previous" else "inactive release or staging file",
                }
                for p in versions.iterdir()
                if p.name not in {"current", active}
            ]

        def summarize():
            from .gateway_lines import foreground_versions, older_gateways

            version = TAG.fullmatch(tag)[1]
            rows = foreground_versions(homes, report["gateways"], version)
            if rows:
                report["foreground_gateways"] = rows
            if older := older_gateways(report["gateways"], rows, version):
                report["older_gateways"] = older
            count = sum("error" in row for row in report["profiles"].values())
            report["profile_errors"] = count
            if count:
                done = "The release is installed. " if "path_version" in report else ""
                report["error"] = f"{done}{count} client profile(s) require repair. See profiles for commands."

        def preflight(python):
            gateways = {str(h): gateway_info(h, launcher) for h in homes}
            report["gateways"] = gateways
            if args.dry_run:
                for home in homes:
                    row = gateways[str(home)]
                    if preserve_gateways and row["running"]:
                        action = "keep_running"
                        row["preview"] = report.get(
                            "gateway_policy", "This gateway will keep running because you selected --keep-gateways."
                        )
                    else:
                        action, row["preview"] = gateway_plan(home, row, tag, python)
                    if row["running"]:
                        row["update_action"] = action
                        if row.get("owned") and not preserve_gateways:
                            prefix = [launcher, "--codex-home", home, "gateway"]
                            row["if_idle"] = command_line([*prefix, "stop", "--if-idle", "5"])
                            row["then"] = command_line([*prefix, "start"])
            if args.unattended and any(
                busy_workers(h) or (gateways[str(h)].get("owned") and gateways[str(h)]["in_flight"] != 0) for h in homes
            ):
                raise ValueError(
                    "Worker or gateway activity prevents unattended update. Repeat it when they are idle. "
                    "Without --unattended the update does not wait for them."
                )
            report["profiles"] = clients(python, homes, launcher, args)
            report.pop("serve_gateways", None)
            if (lines := serve_gateways(python, homes))["gateways"]:
                report["serve_gateways"] = lines
            return gateways

        def install_and_report(destination):
            if evidence := install_version(destination, command):
                report.update(archive=evidence, install=[*command[:-1], evidence["wheel"]])

        candidate_python = python_for(folder / "tools/dot-bridge" if target else root)

        def report_older(gateways, python):
            report["gateways_on_previous_versions"] = {
                name: row["running_version"]
                for name, row in gateways.items()
                if row["running"]
                and row.get("running_version")
                and not gateway_matches(row["running_version"], TAG.fullmatch(tag)[1], python)
            }
            unknown = [name for name, row in gateways.items() if row["running"] and not row.get("running_version")]
            if unknown:
                report["gateways_version_unknown"] = unknown

        if args.dry_run:
            with preview_folder() as tmp:
                if needs_install:
                    preview = tmp / tag
                    install_and_report(preview)
                    verify(preview / "bin" / launcher.name, tag)
                    candidate_python = python_for(preview / "tools/dot-bridge")
                gateways = preflight(candidate_python)
                if preserve_gateways:
                    report_older(gateways, candidate_python)
            report["verify"] = ["installed launcher version", "PATH version", "managed client hashes", "gateway health"]
            summarize()
            return report
        preflight(python_for(versions / active / "tools/dot-bridge" if active else root))
        with public_writer(launcher.parent), writer(root):
            if install_root() != root:
                raise ValueError("Another update replaced the first installation. Repeat the update.")
            if selected(versions) != active:
                raise ValueError("Another update changed the selected release. Repeat the update to check its guests.")
            recheck_guests()
            check_recovery(versions)
            versions.mkdir(exist_ok=True)
            candidate_python = python_for(folder / "tools/dot-bridge" if target else root)
            pending = recover(versions, retry=(TAG.fullmatch(tag)[1], candidate_python), keep=target)
            if pending:
                return dict(report, restart_pending=pending, error="Gateway recovery requires attention.")
            active = selected(versions)
            journal = versions / "previous"
            record = (
                json.loads(read_shared(journal))
                if journal.exists()
                else {"selection": active, "stops": {}, "version": TAG.fullmatch(active or base_tag)[1]}
            )

            record["publishes_first"] = tag

            def stopped(home, instance):
                record["stops"][str(home)] = instance
                atomic_write_text(journal, json.dumps(record))

            try:
                if os.name == "posix" and target and posix_install.unmarked_version(folder):
                    raise ValueError(posix_install.removal_advice(folder))
                if target and (
                    (folder / "installing").exists()
                    or (os.name == "posix" and posix_install.stage_marker(folder) is not None)
                ):
                    raise ValueError("The target installation is still in use or incomplete. Repeat the update.")
                report["install_required"] = target is not None and target != active and not folder.exists()
                if report["install_required"]:
                    # This install writes only into the new release. Retirement checks the old files later.
                    install_and_report(folder)
                if target:
                    verify(folder / "bin" / launcher.name, tag)
                if "old_base" in report and (0, 1, 14) <= number(base_tag) <= (0, 1, 17):
                    try:
                        protect_scheduled_checks(root)
                    except (ValueError, OSError) as exc:
                        raise ValueError(
                            f"The scheduled check could not be redirected ({exc}). Run {report['old_base']['command']}"
                        ) from exc
                gateways = preflight(candidate_python)
                try:
                    recheck_guests()
                except ValueError:
                    if report["install_required"]:
                        # This candidate was never selected. Let normal cleanup check active users and open handles.
                        atomic_write_text(folder / "inactive-since", "0")
                    raise
                atomic_write_text(journal, json.dumps(record))
                point(versions, target)
                verify(on_path, tag)
                report["path_version"] = TAG.fullmatch(tag)[1]
                report["profiles"] = clients(candidate_python, homes, launcher, args, apply=True)
                if preserve_gateways:
                    report["gateways"] = {str(h): gateway_info(h, launcher) for h in homes}
                    report_older(report["gateways"], candidate_python)
                else:
                    report["gateways"] = {
                        str(h): maintenance(
                            h, launcher, gateways[str(h)], tag, python=candidate_python, stopped=stopped
                        )
                        for h in homes
                    }
                journal.unlink()
            except Exception:
                report.pop("path_version", None)
                raise
            finally:
                pending = recover(versions)
                if pending:
                    report["restart_pending"] = pending
                if not any(versions.iterdir()):
                    versions.rmdir()
            if "first_installation" in report:
                from .upgrade_install import PublicationDeferred

                try:
                    replace_first(root, launcher, uv, tag, command[-1])
                except PublicationDeferred as exc:
                    report.pop("old_base", None)
                    report["publication"] = publication_preview(exc.blocked, launcher.parent, tag)
                    report["status"] = "publication_deferred"
                    report["first_installation"].update(
                        status="publication_deferred",
                        blocked=sorted(exc.blocked),
                        message=exc.message,
                    )
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    message = publication_error(tag, exc, report["retry"])
                    report["first_installation"].update(status="manual", message=message)
                    report.pop("old_base", None)
                    raise ValueError(message) from exc
                else:
                    report.pop("old_base", None)
                    report["first_installation"].update(
                        status="replaced", message="The public launchers now start the replacement installation."
                    )
        if blocked and "publication" not in report and (blocked := pending_launchers(root)):
            report["publication"] = publication_preview(blocked, launcher.parent, tag)
            report["status"] = "publication_deferred"
        summarize()
        return report
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, BridgeError) as exc:
        error = str(exc)
        advisories = report.get("installation_advisories", [])
        if error in advisories:
            advisories.remove(error)  # The blocking directory and its command appear in the error itself.
        return dict(report, error=error)
