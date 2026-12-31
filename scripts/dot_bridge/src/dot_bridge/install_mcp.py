# SPDX-License-Identifier: 0BSD
"""Atomic MCP config installer (`install-mcp`) and ~/bin launcher installer (`install`).

Wires `[mcp_servers.dot_bridge]` into Codex config.toml files while preserving
existing comments and formatting, honoring CODEX_HOME precedence, making a
timestamped backup, and writing atomically with Windows os.replace retry.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import datetime as dt
import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from contextlib import ExitStack, nullcontext, suppress
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import tomli_w
from filelock import Timeout

from .windows_console import BACKGROUND
from .profile_locks import FileLock
from .profile_paths import make_directory
from .catalog import (
    ModelCatalog,
    cached_models,
    is_managed_catalog,
    local_catalog_path,
)
from .distribution import CHECKOUT, installed_command
from .errors import ValidationError
from .settings_text import REWRITE_NOTICE, Toml, parse_toml, same
from .fileio import SettingsFile, atomic_write_bytes, read_shared, read_shared_bytes
from .new_names import TOOL_SETS
from .profiles import cg_profiles_config_path, discover_profiles, resolve_profile, selected_profiles
from .registry import process as bridge_env
from .registry import registered_path

MCP_SERVER_NAME = "dot_bridge"
DEFAULT_MODEL_PROVIDER_ID = "dot_bridge"
DEFAULT_MODEL_PROVIDER_NAME = "Dot Bridge"
_LEGACY_PROVIDER_NAME = "Dot Bridge (estimated USD)"
# The launcher pins the home in argv. Older installations also forwarded it.
_UV_ENV_VARS = ("UV_PYTHON_INSTALL_DIR", "UV_OFFLINE")
_GENERATED_ENV_VARS = frozenset(("CODEX_HOME", *_UV_ENV_VARS))
DEFAULT_MODEL_PROVIDER_ENV_KEY = "DOT_BRIDGE_HTTP_TOKEN"
# The gateway's usage route, relative to base_url (".../v1"). Codex calls it for account/rateLimits/read
# when the provider authenticates with its own token (it refuses usage_url otherwise).
USAGE_ROUTE = "/codex/usage"
DEFAULT_TOOL_TIMEOUT_SEC = 300
DEFAULT_STARTUP_TIMEOUT_SEC = 30
SHIM_MODE = 0o755

_TABLE_HEADER_RE = re.compile(r"^\s*\[\[?([^\]]+)\]\]?\s*(?:#.*)?$")
_TOP_MODEL_PROVIDER_RE = re.compile(r"""^\s*(?:model_provider|'model_provider'|"model_provider")\s*=""")
_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CMD_UNSAFE_RE = re.compile(r'["%\r\n\x00-\x1f]')


def project_root() -> Path:
    """Directory of the public command, including the editable developer case."""
    return Path(launcher_command()).parent


def launcher_command(*, root: Path | None = None, platform_name: str | None = None) -> str:
    """Return the platform-appropriate launcher path for config.toml."""
    if root is None and not CHECKOUT:
        return str(installed_command())
    base = (root or Path(CHECKOUT["root"])).resolve()
    plat = platform_name or os.name
    if plat == "nt":
        return str(base / "dot_bridge.cmd")
    return str(base / "dot_bridge")


def desktop_command(launcher, args):
    """Run the selected installation directly when a Windows desktop client owns the first process."""
    if sys.platform != "win32":
        return launcher or launcher_command(), args
    installed = launcher_command()
    if launcher is None or Path(launcher) == Path(installed):
        python = Path(sys.executable).with_name("pythonw.exe")
        script = Path(__file__).with_name("release_layout.py")
        return str(python), ["-I", str(script), "dot_bridge", str(installed), *args]
    return launcher, args


def public_command(entry):
    """Recover the public launcher and its arguments from a saved windowless client entry."""
    command, args = entry.get("command"), entry.get("args")
    if (
        isinstance(command, str)
        and Path(command).is_absolute()
        and Path(command).name.lower() == "pythonw.exe"
        and isinstance(args, list)
        and len(args) >= 4
        and all(isinstance(word, str) for word in args[:4])
        and args[0] == "-I"
        and Path(args[1]).is_absolute()
        and Path(args[1]).parts[-2:] == ("dot_bridge", "release_layout.py")
        and args[2] == "dot_bridge"
        and launcher_directory(args[3])
    ):
        return args[3], args[4:]
    return command, args


def probe_spec(info: dict[str, Any]) -> dict[str, Any]:
    """Compare the negotiated tool stamp with the checkout without echoing arbitrary server data."""
    from .agent_spec import skill_stamp

    version = info.get("server_version")
    stamp = version.partition("+")[2] if isinstance(version, str) else ""
    server = stamp if re.fullmatch("[0-9a-f]{12}", stamp) else None
    local = skill_stamp()
    return {
        "server_spec": server,
        "skill_spec": local,
        "skill_matches_server": server == local if server and local else None,
    }


# Tool sets an installed client entry may pin (`dot_bridge mcp --tool-set`). compute is new in 0.2.0.
MCP_TOOL_SETS = ("workers", "full", "compute")
OLD_TOOL_SET = " and ".join(f"--tool-set {old}, now --tool-set {new}" for old, new in TOOL_SETS.items())


def _configured_tool_set(args: list[str], default: str) -> str:
    """Read both argparse spellings. The last explicit choice wins."""
    words = iter(args)
    for word in words:
        key, sep, value = word.partition("=")
        if key == "--tool-set":
            default = value if sep else next(words, "")
            # An entry written by 0.1.x. The next write leaves the default set out.
            default = TOOL_SETS.get(default, default)
            if default not in MCP_TOOL_SETS:
                raise ValidationError("Expected --tool-set workers, full or compute.")
    return default


def _tool_set_args(tool_set: str) -> list[str]:
    """The default set is never written: a saved entry then means the same to every release."""
    return [] if tool_set == MCP_TOOL_SETS[0] else ["--tool-set", tool_set]


def names_old_tool_set(args: list[str]) -> bool:
    """A saved entry that still selects a tool set by its 0.1.x name. It starts, except with 0.2.0."""
    pairs = zip(args, [*args[1:], ""], strict=False)
    values = (
        word[11:] if word.startswith("--tool-set=") else after for word, after in pairs if word[:10] == "--tool-set"
    )
    return any(value in TOOL_SETS for value in values)


def without_old_tool_set(args: list[str]) -> list[str]:
    """The same arguments with every tool set selection replaced by the last one, in its current spelling."""
    if not names_old_tool_set(args):
        return args
    selected = _tool_set_args(_configured_tool_set(args, MCP_TOOL_SETS[0]))
    out, words = [], iter(args)
    for word in words:
        key, sep, _ = word.partition("=")
        if key == "--tool-set":
            if not sep:
                next(words, None)
            out.extend(selected)
            selected = []
        else:
            out.append(word)
    return out


def validate_worker_effort(effort: str) -> str:
    from .asb import known_efforts
    from .dots_workers import worker_efforts

    choices = worker_efforts(sorted(known_efforts()))
    level = effort.strip().lower()
    if level not in choices:
        raise ValidationError(
            f"Dot workers do not support effort {level!r}. Choose one of {', '.join(choices)} for --default-effort.",
            code="unsupported_effort",
        )
    return level


def validate_worker_model(model: str) -> str:
    """Check the spelling only. The account's catalog decides at each worker_spawn."""
    from .model_aliases import _NAME

    name = model.strip()
    if not _NAME.fullmatch(name) or name.startswith("-"):
        raise ValidationError("Expected a model name or a configured alias for --default-model.")
    return name


def _configured_option(args: list[str], option: str) -> str | None:
    found = None
    words = iter(args)
    for word in words:
        key, sep, value = word.partition("=")
        if key == option:
            found = value if sep else next(words, "")
    return found


def _configured_effort(args: list[str]) -> str | None:
    level = _configured_option(args, "--default-effort")
    return validate_worker_effort(level) if level is not None else None


def _configured_model(args: list[str]) -> str | None:
    model = _configured_option(args, "--default-model")
    return validate_worker_model(model) if model is not None else None


def inspect_server(
    entry: dict[str, Any], home: Path, *, probe: bool = False, profile_config: Path | None = None
) -> dict[str, Any]:
    """Distinguish configuration, executable discovery and a real protocol handshake."""
    command = entry.get("command")
    args = entry.get("args")
    resolved = None
    if isinstance(command, str) and command:
        path = Path(command)
        if path.is_absolute():
            if path.is_file() and os.access(path, os.X_OK):
                resolved = command
        else:
            resolved = shutil.which(command)
    status = {
        "command": command,
        "command_resolves": bool(resolved),
        "reachable": None if resolved else False,
        "repair": "dot_bridge install-mcp",
        # The server's Codex-credit opt-in (credits.py); doctor reports where it is enabled.
        "allow_codex_credits": isinstance(args, list) and "--allow-codex-credits" in args,
    }
    options = args if isinstance(args, list) and all(isinstance(a, str) for a in args) else []
    try:
        effort = _configured_effort(options)
    except ValidationError as exc:
        status["effort_error"] = str(exc)
        effort = None
    try:
        model = _configured_model(options)
    except ValidationError as exc:
        status["model_error"] = str(exc)
        model = None
    tool_set = _configured_tool_set(options, "workers")
    status["tool_set"] = tool_set
    if names_old_tool_set(options):
        status["old_name"] = OLD_TOOL_SET
    forwarded = entry.get("env_vars")
    if isinstance(forwarded, list):
        missing = sorted(key for key in _GENERATED_ENV_VARS if key in forwarded and not bridge_env.get(key))
        if missing:
            status["missing_generated_env_vars"] = missing
    expected = build_mcp_server_entry(home, tool_set=tool_set, default_effort=effort, default_model=model)
    direct_command = options[:3] == ["-P", "-m", "dot_bridge"]
    expected_public, expected_args = public_command(expected)
    saved_public, saved_args = public_command(entry)
    expected_command = sys.executable if direct_command else expected["command"]
    status["different_install"] = bool(command and Path(str(command)) != Path(expected_command))
    status["pinned_home"] = bool(
        isinstance(saved_args, list) and (saved_args[:2] == expected_args[:2] or saved_args[3:5] == expected_args[:2])
    )
    if not resolved or not probe:
        return status
    # Only probe one of our own complete argv patterns. Never run arbitrary commands from config.
    patterns = [expected_args]
    if labels := _configured_option(options, "--profiles"):
        config = cg_profiles_config_path(profile_config)
        try:
            discovery = resolve_profile(codex_home=home, config_path=config if config.is_file() else None)
            labels = ",".join(selected_profiles(discovery, labels))
            generated = build_mcp_server_entry(
                home,
                profiles=labels,
                profile_config=config if config.is_file() else None,
                tool_set=tool_set,
                default_effort=effort,
                default_model=model,
            )
            patterns.append(public_command(generated)[1])
        except ValidationError:
            pass
    if tool_set == "workers":
        # An entry may name the default set. Never admit other flags to a probe.
        patterns.append([*expected_args[:3], "--tool-set", tool_set, *expected_args[3:]])
    known = without_old_tool_set(options)
    launcher = Path(resolved).resolve() == Path(expected_public).resolve() and known in patterns
    desktop = (
        saved_public != command
        and Path(resolved).resolve() == Path(expected["command"]).resolve()
        and options[:4] == expected["args"][:4]
        and without_old_tool_set(saved_args) in patterns
    )
    direct = Path(resolved).resolve() == Path(sys.executable).resolve() and known in [
        ["-P", "-m", "dot_bridge", *pattern] for pattern in patterns
    ]
    if not (launcher or desktop or direct):
        status["probe_skipped"] = "Only the pinned bridge launcher can be probed."
        return status
    messages = [
        {
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "clientInfo": {"name": "bridge-doctor", "version": "1"},
                "capabilities": {},
            },
        },
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
    ]
    payload = "".join(json.dumps({"jsonrpc": "2.0", **msg}) + "\n" for msg in messages)
    try:
        proc = subprocess.run(
            [resolved, *args],
            input=payload,
            capture_output=True,
            timeout=DEFAULT_STARTUP_TIMEOUT_SEC,
            encoding="utf-8",
            env={**bridge_env.copy(), "CODEX_HOME": str(home)},
            check=True,
            **BACKGROUND,
        )
        replies = [json.loads(line) for line in proc.stdout.splitlines()]
        init, listing = replies
        tools = listing["result"]["tools"]
        status["reachable"] = bool(
            init["id"] == 1
            and init["result"]["protocolVersion"]
            and listing["id"] == 2
            and tools
            and all(tool["name"] for tool in tools)
        )
        status["tool_count"] = len(tools)
        status.update(probe_spec(init["result"].get("serverInfo") or {}))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        status["reachable"] = False
    return status


def build_mcp_server_entry(
    codex_home: Path,
    *,
    command: str | None = None,
    profiles: str | None = None,
    profile_config: Path | None = None,
    tool_set: str = "workers",
    default_effort: str | None = None,
    default_model: str | None = None,
    allow_cross_profile: bool = False,
    allow_direct_refresh: bool = False,
    tool_timeout_sec: int = DEFAULT_TOOL_TIMEOUT_SEC,
    startup_timeout_sec: int = DEFAULT_STARTUP_TIMEOUT_SEC,
    required: bool = True,
) -> dict[str, Any]:
    args = ["--codex-home", str(codex_home.resolve())]
    if allow_cross_profile:
        args.append("--allow-cross-profile")
    if allow_direct_refresh:
        args.append("--allow-direct-refresh")
    args.append("mcp")
    if tool_set not in MCP_TOOL_SETS:
        raise ValidationError("Expected tool_set workers, full or compute.")
    args.extend(_tool_set_args(tool_set))
    if profiles is not None:
        args.extend(["--profiles", profiles])
        if profile_config:
            args.extend(["--config", str(profile_config.resolve())])
    if default_effort is not None:
        args.extend(["--default-effort", validate_worker_effort(default_effort)])
    if default_model is not None:
        args.extend(["--default-model", validate_worker_model(default_model)])
    cmd, args = desktop_command(command, args)
    return {
        "command": cmd,
        "args": args,
        # Codex filters the launcher environment. Keep explicit uv interpreter
        # locations and offline mode, without forwarding index credentials.
        "env_vars": [key for key in _UV_ENV_VARS if bridge_env.get(key)],
        "required": required,
        "tool_timeout_sec": int(tool_timeout_sec),
        "startup_timeout_sec": int(startup_timeout_sec),
    }


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    atomic_write_bytes(path, data, mode=mode)


def _atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def _dominant_newline(text: str) -> str:
    """The newline most of the file uses, so an inserted block matches its neighbours."""
    crlf = text.count("\r\n")
    return "\r\n" if crlf and crlf * 2 >= text.count("\n") else "\n"


def _read_config_text(path: Path) -> tuple[str, bool]:
    """(text exactly as stored, had a UTF-8 BOM). No newline translation, unlike read_text."""
    raw = read_shared_bytes(path)
    bom = raw.startswith(b"\xef\xbb\xbf")
    return raw[3 if bom else 0 :].decode("utf-8"), bom


def _write_config_text(settings: SettingsFile, text: str, *, bom: bool, original: str | None) -> None:
    prefix = b"\xef\xbb\xbf" if bom else b""
    # Links in two profiles can lead to one file, and each profile has its own lock.
    with settings.writer():
        settings.write(prefix + text.encode(), None if original is None else prefix + original.encode())


def _with_newline(block: str, newline: str) -> str:
    return block.replace("\r\n", "\n").replace("\n", newline) if newline != "\n" else block


def _backup_file(path: Path) -> Path | None:
    if not path.is_file():
        return None
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(f"{path.name}.dot_bridge-backup-{stamp}")
    # Pruning can leave gaps. Never reuse an earlier suffix within this second.
    counter = 1
    for sibling in path.parent.glob(backup.name + "-*"):
        suffix = sibling.name[len(backup.name) + 1 :]
        if suffix.isdecimal():
            counter = max(counter, int(suffix) + 1)
    if counter > 1:
        backup = path.with_name(f"{path.name}.dot_bridge-backup-{stamp}-{counter}")
        counter += 1
    while True:
        try:
            dest = os.fdopen(
                os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600), "wb"
            )
        except FileExistsError:
            backup = path.with_name(f"{path.name}.dot_bridge-backup-{stamp}-{counter}")
            counter += 1
        else:
            break
    try:
        with dest, path.open("rb") as source:
            shutil.copyfileobj(source, dest)
        shutil.copystat(path, backup)
    except BaseException:
        with suppress(OSError):  # The first fault is the one to report.
            backup.unlink()
        raise
    return backup


DEFAULT_KEEP_BACKUPS = 5
keep_backups = ContextVar("keep_backups", default=DEFAULT_KEEP_BACKUPS)


def _backup_identity(path):
    """Do not trust the name alone, or inspect the contents of old copies."""
    info = path.lstat()
    if (
        not info.st_ino
        or info.st_nlink != 1
        or getattr(info, "st_reparse_tag", 0)
        or path.is_symlink()
        or not path.is_file()
    ):
        return None
    return [
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        getattr(info, "st_birthtime_ns", 0),
    ]


def _backup_index(home):
    path = registered_path(home, "D/backup-index.json")
    try:
        data = json.loads(read_shared(path))
        if not isinstance(data, dict) or path.is_symlink():
            raise ValueError
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        raise ValidationError(
            "Backup ownership is unknown. Check .dot_bridge/backup-index.json. Run dot_bridge backups list."
        ) from None
    return path, data


def _index_copy(path):
    return path.with_name("backup-index.good.json")


def _write_index(path, index):
    text = json.dumps(index)
    _atomic_write_text(path, text, mode=0o600)
    _atomic_write_text(
        _index_copy(path), json.dumps(dict(index=text, digest=hashlib.sha256(text.encode()).hexdigest())), mode=0o600
    )


def _recover_index(home):
    path = registered_path(home, "D/backup-index.json")
    backup = _index_copy(path)
    if path.is_symlink() or backup.is_symlink():
        return False
    try:
        if path.exists():
            try:
                if isinstance(json.loads(read_shared(path)), dict):
                    return False
            except ValueError:
                pass
        row = json.loads(read_shared(backup))
        text = row["index"]
        if hashlib.sha256(text.encode()).hexdigest() != row["digest"] or not isinstance(json.loads(text), dict):
            return False
    except (TypeError, ValueError, AttributeError, KeyError, OSError):
        return False
    # Never infer ownership from names. Prune still checks each file identity.
    _atomic_write_text(path, text, mode=0o600)
    return True


def _tracked_backup(home, target):
    """Record ownership before replacing the target. Only setup's locked writers call this."""
    if not target.is_file():
        return None
    _recover_index(home)
    path, index = _backup_index(home)
    backup = _backup_file(target)
    if backup and (identity := _backup_identity(backup)):
        index[backup.name] = identity
        _write_index(path, index)
    return backup


def backup_report(home, *, prune=False, dry_run=False, created=(), include_unindexed=False, confirm=None):
    """Caller holds config_lock for writes. Rotate only registered, unchanged copies of these two targets."""
    keep = keep_backups.get()
    if keep < 0:
        raise ValidationError(
            "Negative backup count. Run dot_bridge backups list with --keep-backups 0 for unlimited copies."
        )
    path, index = _backup_index(home)
    prior = index.copy()
    targets = {}
    if confirm is not None and not include_unindexed:
        raise ValidationError("Use --confirm only with --include-unindexed.")
    if include_unindexed and not confirm:
        dry_run = True
    removals = {}
    for target in (home / "config.toml", local_catalog_path(home)):
        prefix = target.name + ".dot_bridge-backup-"
        if created and not any(p and p.name.startswith(prefix) for p in created):
            continue
        pattern = re.compile(re.escape(prefix) + r"(\d{8}T\d{6}Z)(?:-([1-9]\d*))?")
        found = {}
        for item in target.parent.glob(prefix + "*"):
            if match := pattern.fullmatch(item.name):
                found[item.name] = (match[1], int(match[2] or 0))
        owned = {}
        regular = {}
        for name in sorted(found, key=found.get):
            item = target.parent / name
            identity = _backup_identity(item)
            if identity:
                regular[name] = identity
            if identity and index.get(name) == identity:
                owned[name] = identity
        # Protect both the chronological edges and any copy just returned by this write.
        unverified = len(found) - len(owned)
        candidates = list(owned)[1:-keep] if keep else []
        if include_unindexed and keep:
            candidates.extend(name for name in list(regular)[1:-keep] if name not in index)
        candidates = [name for name in candidates if target.parent / name not in created]
        removals.update({target.parent / name: regular[name] for name in candidates})
        if prune and not dry_run:
            for name in candidates:
                if name not in owned:
                    unverified -= 1
                index.pop(name, None)
                del found[name]
        targets[target.name] = dict(
            count=len(found),
            unverified=unverified,
            files=sorted(found, key=found.get),
            **({"removed" if prune and not dry_run else "would_remove": candidates}),
        )
    review = {}
    if include_unindexed:
        token = hashlib.sha256(json.dumps([(str(p), v) for p, v in removals.items()]).encode()).hexdigest()[:16]
        if confirm and confirm != token:
            raise ValidationError("Backup list changed. Review backups prune --include-unindexed again.")
        if removals and dry_run:
            review = {
                "confirm": token,
                "next_step": f"Review would_remove. Repeat with --confirm {token} to delete exactly these files.",
            }
    if prune and not dry_run:
        for item, identity in removals.items():
            if _backup_identity(item) != identity:
                raise ValidationError("A backup changed. Review backups before pruning again.")
            item.unlink()
    if prune and not dry_run and index != prior:
        _write_index(path, index)
    return dict(keep_backups=keep, targets=targets, dry_run=dry_run, **review)


def _rotate(home, *created):
    if any(created):
        backup_report(home, prune=True, created=created)


def _post_commit_rotation(home, *created):
    # The provider and catalog are already committed. Never unwind a matching gateway port.
    try:
        _rotate(home, *created)
    except (OSError, ValidationError):
        return {
            "status": "partial",
            "warning": "Settings saved but backup rotation failed. Run dot_bridge backups list.",
        }
    return {}


def _matches_header(header: str, table: str, name: str) -> bool:
    try:
        parsed = tomllib.loads(f"[{header}]")
    except tomllib.TOMLDecodeError:
        return False
    return name in parsed.get(table, {})


def _verified_splice(candidate: str, expected: dict[str, Any], original: str, rewritten=None) -> str:
    # A header-like line inside a multiline string can fool a line-based splice.
    try:
        if same(tomllib.loads(candidate), expected):
            return candidate
    except tomllib.TOMLDecodeError:
        pass
    if rewritten is not None:
        rewritten.append("file")
    rendered = _with_newline(tomli_w.dumps(expected), _dominant_newline(original))
    if not same(tomllib.loads(rendered), expected):
        raise ValidationError("Cannot preserve the configuration values. Review the file before retrying.")
    return rendered


def _warn_rewrite(rewritten, backup):
    if rewritten:
        print(
            f"{REWRITE_NOTICE} {'file' if 'file' in rewritten else 'section'}. Backup: {backup}",
            file=sys.stderr,
        )


def _render_server_section(entry: dict[str, Any], name: str) -> str:
    return tomli_w.dumps({"mcp_servers": {name: entry}}).strip() + "\n"


def _splice_toml_section(
    original_text: str, *, entry: dict[str, Any] | None, name: str = MCP_SERVER_NAME, rewritten=None
) -> str:
    """Insert, replace, or remove [mcp_servers.<name>] while preserving comments & formatting."""
    data = parse_toml(original_text)
    servers = data.get("mcp_servers", {})
    nl = _dominant_newline(original_text)
    try:
        layout = Toml(original_text)
        if entry is None:
            return layout.remove(("mcp_servers", name))
        if name not in servers:
            return layout.insert_server(name, entry, _with_newline(_render_server_section(entry, name), nl), nl)
        previous = servers[name]
        servers[name] = entry
        candidate = layout.update(("mcp_servers", name), previous, entry, nl)
        if same(tomllib.loads(candidate), data):
            return candidate
    except (KeyError, IndexError, ValueError, TypeError):
        pass
    if rewritten is not None:
        rewritten.append(name)
    lines = original_text.splitlines(keepends=True)
    new_lines: list[str] = []
    skip = False
    replaced = False
    nl = _dominant_newline(original_text)
    section_block = _with_newline(_render_server_section(entry, name), nl) if entry is not None else ""

    for line in lines:
        m = _TABLE_HEADER_RE.match(line)
        if m:
            if _matches_header(m.group(1), "mcp_servers", name):
                if not replaced and entry is not None:
                    new_lines.append(section_block)
                    replaced = True
                skip = True
                continue
            skip = False
        if not skip:
            new_lines.append(line)

    if entry is not None and not replaced:
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines[-1] = new_lines[-1] + nl
        if new_lines and new_lines[-1].strip() != "":
            new_lines.append(nl)
        new_lines.append(section_block)

    return "".join(new_lines)


# Each release installs both names. A PATH name has no folder, so a .ps1 can only be meant with one.
BARE_LAUNCHERS = tuple(name + end for name in ("dot_bridge", "dot-bridge") for end in ("", ".cmd", ".exe"))


def launcher_directory(command: Any) -> Path | None:
    """Recognize checkout launchers even after the previous checkout disappeared."""
    if isinstance(command, str):
        path = Path(command)
        if path.is_absolute() and path.name.lower() in (*BARE_LAUNCHERS, "dot_bridge.ps1"):
            return path.parent
    return None


def _bridge_arguments(current: dict[str, Any]) -> tuple[list[str], int]:
    """Recognize the old Python form and native bridge commands without executing either."""
    import argparse

    from .cli import _make_global_parent

    if not isinstance(current, dict) or "url" in current:
        raise ValidationError("The dot_bridge MCP entry is not a local launcher.")
    command, args = public_command(current)
    args = [] if "args" not in current else args
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ValidationError("Expected a list of arguments for dot_bridge MCP.")
    refusal = "Another command owns this MCP entry. Review config.toml."
    native = launcher_directory(command) or command in BARE_LAUNCHERS
    if (native or command is None) and not args:
        return [], 0
    # Older policy-only tables left the command to setup.
    if args[:3] == ["-P", "-m", "dot_bridge"]:
        if command is not None and not (
            isinstance(command, str) and re.fullmatch(r"python(?:3(?:[.]\d+)?)?(?:[.]exe)?", Path(command).name, re.I)
        ):
            raise ValidationError(refusal)
        args = args[3:]
    elif command is not None and not native:
        raise ValidationError(refusal)

    # A path, profile or argument to another subcommand can also be named "mcp".
    parser = _make_global_parent(suppress_defaults=True)
    parser.allow_abbrev = False
    parser.exit_on_error = False
    parser.add_argument("remaining", nargs=argparse.REMAINDER)
    try:
        parsed, unknown = parser.parse_known_args(args)
    except argparse.ArgumentError as exc:
        raise ValidationError(refusal) from exc
    if unknown or parsed.remaining[:1] != ["mcp"]:
        raise ValidationError(refusal)
    return args, len(args) - len(parsed.remaining)


def _merge_mcp_entry(current: dict[str, Any], desired: dict[str, Any]) -> dict[str, Any]:
    """Refresh the pinned launcher and effort without resetting user policy or tool options."""
    args, command_index = _bridge_arguments(current)
    if "env_vars" in current:
        names = current["env_vars"]
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValidationError("Expected a list of environment names for dot_bridge MCP.")
        # Older entries have no ownership metadata. Retire only names the bridge generated.
        wanted = desired["env_vars"]
        retained = (key for key in names if key not in _GENERATED_ENV_VARS or key in wanted)
        current = {**current, "env_vars": list(dict.fromkeys([*retained, *wanted]))}
    cwd = current.get("cwd")
    if isinstance(cwd, str):
        previous = launcher_directory(public_command(current)[0])
        destination = launcher_directory(public_command(desired)[0])
        if destination and previous != destination and Path(cwd) == previous:
            current = {**current, "cwd": str(destination)}
    if not args:
        return {**desired, **current, "command": desired["command"], "args": desired["args"]}
    defaults = desired["args"]
    wanted = defaults[defaults.index("mcp") + 1 :]
    tool_set = _configured_tool_set(args, _configured_tool_set(wanted, MCP_TOOL_SETS[0]))
    wanted = wanted[2:] if wanted[:1] == ["--tool-set"] else wanted
    replaced = {"--codex-home", "--profile", "--tool-set"}
    replaced.update({"--default-effort", "--default-model"}.intersection(defaults))
    options = []
    words = enumerate(args)
    for index, word in words:
        if index == command_index:
            options.extend(["mcp", *_tool_set_args(tool_set)])
            continue
        key, sep, _ = word.partition("=")
        if key in replaced:
            if not sep:
                next(words, None)
        else:
            options.append(word)
    return {
        **desired,
        **current,
        "command": desired["command"],
        "args": [*defaults[: defaults.index("--codex-home") + 2], *options, *wanted],
    }


def config_lock(home: Path) -> FileLock:
    from .analytics import _ensure_private_dir

    root = home.expanduser().resolve() / ".dot_bridge"
    try:
        _ensure_private_dir(root)
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise ValidationError(f"Setup needs space for {root}. Free space on that disk.") from exc
        if exc.errno == errno.EROFS:
            raise ValidationError(f"The disk for {root} is read-only. Select a writable profile home.") from exc
        if isinstance(exc, PermissionError):
            raise ValidationError(f"Setup cannot prepare {root}. Check write access to the profile home.") from exc
        raise
    # setup, use and catalog fill nest the same per-thread reentrant lock.
    return FileLock(root / "setup.lock", timeout=10, is_singleton=True)


def config_writer(fn):
    @wraps(fn)
    def locked(*args, **kwargs):
        if kwargs.get("dry_run"):
            return fn(*args, **kwargs)
        home = args[0] if args else kwargs["codex_home"]
        with config_lock(home):
            return fn(*args, **kwargs)

    return locked


def provider_name_advice(home, entry):
    """A dotted CLI override can create an incomplete provider even when OpenAI is selected."""
    if isinstance(entry, dict):
        name = entry.get("name")
        if isinstance(name, str) and name.strip():
            return None
        return "The dot_bridge provider needs a name. Run dot_bridge post-install for this home."
    if home != Path.home() / ".codex":
        return (
            "This home has no dot_bridge provider. Remove unused model_providers.dot_bridge overrides "
            'or include -c model_providers.dot_bridge.name="Dot_Bridge" with any partial overrides.'
        )
    return None


@config_writer
def update_codex_config(
    codex_home: Path,
    *,
    command: str | None = None,
    profiles: str | None = None,
    profile_config: Path | None = None,
    tool_set: str = "workers",
    default_effort: str | None = None,
    default_model: str | None = None,
    preserve_settings: bool = False,
    bootstrap: bool = False,
    required: bool | None = None,
    allow_cross_profile: bool = False,
    allow_direct_refresh: bool = False,
    tool_timeout_sec: int | None = None,
    startup_timeout_sec: int | None = None,
    uninstall: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Safely update `$CODEX_HOME/config.toml` preserving comments with backup + atomic replace."""
    resolved_home = codex_home.expanduser().resolve()
    config_path = registered_path(resolved_home, "H/config.toml")
    settings = SettingsFile(config_path)
    existed = config_path.is_file()
    original_text = ""
    bom = False
    data: dict[str, Any] = {}
    if existed:
        try:
            original_text, bom = _read_config_text(config_path)
            data = parse_toml(original_text)
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ValidationError(f"Could not parse {config_path}: {exc}") from exc

    servers = data.get("mcp_servers")
    if servers is not None and not isinstance(servers, dict):
        raise ValidationError(f"Expected [mcp_servers] table in {config_path}, found {type(servers).__name__}.")
    servers_dict = servers if isinstance(servers, dict) else {}
    current = servers_dict.get(MCP_SERVER_NAME)
    if current is not None:
        _bridge_arguments(current)
    previous = launcher_directory(public_command(current)[0]) if isinstance(current, dict) else None
    if bootstrap and uninstall and MCP_SERVER_NAME in servers_dict:
        args, _ = _bridge_arguments(current)
        if not previous or not args or Path(public_command(current)[0]) != Path(launcher_command()):
            raise ValidationError("This MCP entry belongs to another installation. Review config.toml.")

    if uninstall:
        existed_entry = MCP_SERVER_NAME in servers_dict
        changed = existed_entry
        desired: dict[str, Any] | None = None
    else:
        # Short Codex turns can omit optional servers that are still starting.
        was_required = current.get("required", True) if isinstance(current, dict) else True
        desired = build_mcp_server_entry(
            resolved_home,
            profiles=profiles,
            profile_config=profile_config,
            required=was_required if required is None else required,
            command=command,
            tool_set=tool_set,
            default_effort=default_effort,
            default_model=default_model,
            allow_cross_profile=allow_cross_profile,
            allow_direct_refresh=allow_direct_refresh,
            tool_timeout_sec=tool_timeout_sec if tool_timeout_sec is not None else DEFAULT_TOOL_TIMEOUT_SEC,
            startup_timeout_sec=startup_timeout_sec if startup_timeout_sec is not None else DEFAULT_STARTUP_TIMEOUT_SEC,
        )
        if (preserve_settings or bootstrap) and current is not None:
            desired = _merge_mcp_entry(current, desired)
            _configured_effort(desired["args"])
            _configured_model(desired["args"])
            if required is not None:
                desired["required"] = required
        elif isinstance(current, dict) and any(k not in desired or k == "env_vars" for k in current):
            # Explicit installs replace CLI options, but the local environment
            # belongs to the user. Only carry it forward from a bridge entry.
            merged = _merge_mcp_entry(current, desired)
            desired = {**merged, **desired, "env_vars": merged["env_vars"]}
        for key, override in (("tool_timeout_sec", tool_timeout_sec), ("startup_timeout_sec", startup_timeout_sec)):
            if override is not None:
                desired[key] = int(override)
            elif isinstance(current, dict) and key in current:
                desired[key] = current[key]
        if desired.get("env_vars") == []:
            del desired["env_vars"]
        changed = current != desired

    mcp_changed = changed
    provider = None
    provider_changes = []
    advice = None
    if not uninstall:
        from .desktop import _provider_entry

        # Repinning is limited to active, managed gateways. The label also belongs to inactive profiles.
        if (preserve_settings or bootstrap) and data.get("model_provider") == DEFAULT_MODEL_PROVIDER_ID:
            provider = migrated_provider(data, resolved_home)
            if provider is not None:
                provider_changes.append("provider auth")
        existing_provider = _provider_entry(data)
        providers = data.get("model_providers")
        entry = providers.get(DEFAULT_MODEL_PROVIDER_ID) if isinstance(providers, dict) else None
        advice = provider_name_advice(resolved_home, entry)
        # Profile refresh preserves user-managed provider settings. Report the repair there,
        # and apply it on explicit install or update.
        repair_name = isinstance(entry, dict) and advice and not preserve_settings
        if _legacy_provider_label(existing_provider, resolved_home) or repair_name:
            provider = {**(provider or existing_provider), "name": DEFAULT_MODEL_PROVIDER_NAME}
            provider_changes.append("provider name")
            advice = None
        changed |= provider is not None
    rendered = original_text
    if changed:
        if bootstrap and re.search(r"""(?im)(?:token|api[_-]?key|password|authorization)["']?\s*=""", original_text):
            raise ValidationError("Review possible inline credentials before allowing config backups.")
        # First try comment-preserving section splice; verify round-trip parses to exact expected state.
        rewritten = []
        candidate = (
            _splice_toml_section(original_text, entry=desired, rewritten=rewritten) if mcp_changed else original_text
        )
        updated_servers = dict(servers_dict)
        if uninstall:
            del updated_servers[MCP_SERVER_NAME]
        else:
            updated_servers[MCP_SERVER_NAME] = desired
        expected = dict(data)
        # An explicit parent table (including an empty inline table) is
        # user-owned. An implicit table vanishes with its last member.
        explicit_parent = False
        if uninstall and not updated_servers:
            try:
                layout = Toml(original_text)
                explicit_parent = ("mcp_servers",) in layout.headers or ("mcp_servers",) in layout.fields
            except (KeyError, IndexError, ValueError, TypeError):
                pass  # Use the verified fallback below.
        if updated_servers or explicit_parent:
            expected["mcp_servers"] = updated_servers
        else:
            expected.pop("mcp_servers", None)
        if provider is not None:
            expected["model_providers"] = {**data["model_providers"], DEFAULT_MODEL_PROVIDER_ID: provider}
            candidate = _splice_provider_toml(
                candidate, provider_id=DEFAULT_MODEL_PROVIDER_ID, entry=provider, set_default=False, clear_default=False
            )
        rendered = _verified_splice(candidate, expected, original_text, rewritten)

    backup_path: Path | None = None
    if changed and not dry_run:
        backup_path = _tracked_backup(resolved_home, config_path)
        _warn_rewrite(rewritten, backup_path)
        _write_config_text(settings, rendered, bom=bom, original=original_text if existed else None)
        maintenance = _post_commit_rotation(resolved_home, backup_path)

    others = []
    if not uninstall and not preserve_settings:
        from .client_entries import repair_codex_file

        others = repair_codex_file(resolved_home, public_command(desired)[0], apply=not dry_run, managed=False)
    task_changed = False
    if sys.platform == "win32" and bootstrap and not uninstall:
        from .user_scheduler import upgrade_gateway_task

        task_changed = upgrade_gateway_task(resolved_home, Path(public_command(desired)[0]), preview=dry_run)
    status_changed = task_changed or changed or any(row["action"] in ("repair", "repaired") for row in others)
    switching = None
    if desired and previous and public_command(current)[0] != public_command(desired)[0]:
        switching = f"Switching MCP from {current['command']} to {desired['command']}"
    return {
        "codex_home": str(resolved_home),
        "config_path": str(config_path),
        "switching": switching,
        "mcp_changed": mcp_changed,
        "provider_changed": provider is not None,
        "provider_changes": provider_changes,
        "provider_advice": advice,
        "status": "no change" if not status_changed else "would update" if dry_run else "updated",
        **(maintenance if changed and not dry_run else {}),
        "changed": status_changed,
        **({"other_entries": others} if others else {}),
        "dry_run": dry_run,
        "action": "uninstall" if uninstall else "install",
        "backup_path": str(backup_path) if backup_path else None,
        "entry": None
        if uninstall or preserve_settings
        else {
            k: v
            for k, v in desired.items()
            if k in {"command", "args", "env_vars", "required", "tool_timeout_sec", "startup_timeout_sec"}
        },
    }


def install_mcp_for_targets(
    *,
    required: bool | None = None,
    codex_home: Path | None = None,
    profile_name: str | None = None,
    all_profiles: bool = False,
    config_path: Path | None = None,
    command: str | None = None,
    profiles: str | None = None,
    tool_set: str = "workers",
    default_effort: str | None = None,
    default_model: str | None = None,
    allow_cross_profile: bool = False,
    allow_direct_refresh: bool = False,
    uninstall: bool = False,
    dry_run: bool = False,
    env: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    targets: list[tuple[str, Path]] = []
    if all_profiles:
        discovered = discover_profiles(config_path, require_config_exists=config_path is not None)
        seen: set[str] = set()
        for prof in discovered:
            key = os.path.normcase(str(prof.codex_home.resolve()))
            if key in seen:
                continue
            seen.add(key)
            targets.append((prof.name, prof.codex_home))
    else:
        # Use resolve_profile so --codex-home, --profile, CODEX_HOME env, and missing-dir guards stay uniform.
        pctx = resolve_profile(
            codex_home=codex_home,
            profile=profile_name,
            require_existing_codex_home=True,
            config_path=config_path,
            env=env,
        )
        targets.append((pctx.name, pctx.codex_home))

    if profiles is not None:
        profile_config = cg_profiles_config_path(config_path)
        discovery = resolve_profile(config_path=config_path, require_existing_codex_home=False, env=env)
        profiles = ",".join(selected_profiles(discovery, profiles))
    else:
        profile_config = None

    results: list[dict[str, Any]] = []
    for name, home in targets:
        with nullcontext() if dry_run else config_lock(home):
            res = update_codex_config(
                home,
                required=required,
                profiles=profiles,
                profile_config=profile_config if profile_config and profile_config.is_file() else None,
                command=command,
                tool_set=tool_set,
                default_effort=default_effort,
                default_model=default_model,
                allow_cross_profile=allow_cross_profile,
                allow_direct_refresh=allow_direct_refresh,
                uninstall=uninstall,
                dry_run=dry_run,
            )
            if not uninstall:
                from .documentation import refresh

                res["documents"] = refresh(home, preview=dry_run)
        res["profile"] = name
        results.append(res)
    return results


def managed_auth(home: Path) -> dict[str, Any]:
    """Codex invokes this command for the current bearer, including after rotation."""
    command, args = desktop_command(None, ["--codex-home", str(home.resolve()), "gateway", "token"])
    return {
        "command": command,
        "args": args,
        "timeout_ms": 45000,
        "refresh_interval_ms": 1000,
        "cwd": str(project_root()),
    }


def _custom_credentials(entry: dict[str, Any]) -> bool:
    if entry.get("experimental_bearer_token") or entry.get("env_key") not in (None, DEFAULT_MODEL_PROVIDER_ENV_KEY):
        return True
    if "auth" not in entry:
        return False
    # Recognize a prior checkout's managed command so setup can repin it.
    auth = entry["auth"]
    command, args = public_command(auth) if isinstance(auth, dict) else (None, None)
    return not (
        isinstance(args, list)
        and len(args) == 4
        and args[0] == "--codex-home"
        and args[-2:] == ["gateway", "token"]
        and launcher_directory(command) is not None
    )


def _repinned_auth(entry: dict[str, Any], home: Path) -> dict[str, Any] | None:
    if "auth" not in entry or entry.get("requires_openai_auth") or _custom_credentials(entry):
        return None
    auth = entry["auth"]
    desired = managed_auth(home)
    previous, args = public_command(auth)
    if args != public_command(desired)[1]:
        return None
    updated = dict(auth, command=desired["command"], args=desired["args"])
    if isinstance(auth.get("cwd"), str) and Path(auth["cwd"]) == launcher_directory(previous):
        updated["cwd"] = str(project_root())
    return updated


PROVIDER_RETRIES = {"request_max_retries": 4, "stream_max_retries": 6, "stream_idle_timeout_ms": 90000}


def _legacy_provider_label(entry, home):
    """Recognize historical stubs and managed gateways without renaming custom providers."""
    if entry.get("name") != _LEGACY_PROVIDER_NAME or _custom_credentials(entry):
        return False
    if entry.keys() <= {"name", "requires_openai_auth"}:
        return True
    base = entry.get("base_url")
    if base is None:
        return _repinned_auth(entry, home) is not None
    return (
        isinstance(base, str)
        and bool(re.fullmatch(r"http://(?:127\.0\.0\.1|localhost):[0-9]+/v1", base))
        and entry.get("model_catalog_url") in (base + "/codex/models", base + "/codex/models/all")
        and managed_usage_matches(entry, base)
    )


def migrated_provider(config: dict[str, Any], home: Path) -> dict[str, Any] | None:
    """Move only a managed command for this home, leaving routing and credential choices intact."""
    from .desktop import _provider_entry

    entry = _provider_entry(config)
    updated = _repinned_auth(entry, home)
    if updated is None:
        return None
    migrated = {**PROVIDER_RETRIES, **entry, "auth": updated}
    return migrated if migrated != entry else None


def _setup_local(
    home: Path, port: int | None, effort: str, max_models: bool, dry_run: bool, tool_set: str, no_agents_md=False
) -> dict[str, Any]:
    from .desktop import _switch_backend, backend_state, read_config_strict, use_backend
    from .documentation import refresh
    from .gateway import managed_owner

    config = read_config_strict(home)
    options = dict(tool_set=tool_set, default_effort=effort, preserve_settings=True)
    mcp = update_codex_config(home, dry_run=True, **options)
    state = backend_state(home, config)
    # An explicit switch to OpenAI wins even when the profile retains its gateway.
    dots = port is not None and config.get("model_provider", DEFAULT_MODEL_PROVIDER_ID) == DEFAULT_MODEL_PROVIDER_ID
    changes = []
    notices = []
    catalog_pending = False
    signed = False
    if dots:
        entry = config.get("model_providers", {}).get(DEFAULT_MODEL_PROVIDER_ID, {})
        if _custom_credentials(entry) or ("auth" in entry and _repinned_auth(entry, home) is None):
            raise ValidationError("This provider uses custom credentials. Check the gateway settings before setup.")
        signed = entry.get("requires_openai_auth", False)
        # A preview validates the future provider without moving an existing listener.
        # Only guarded gateway configure can migrate it. Apply always checks the live port.
        owner = managed_owner(home) if dry_run else None
        moving = owner and owner["running"] and owner["port"] != port
        configure = _switch_backend if moving else use_backend
        if moving:
            notices.append("Use cg_profile install to verify gateway ownership and move the listener.")
        result = configure(
            home, "dots", signed_in=signed, port=port, dry_run=dry_run, gateway_fetch=None, max_models=max_models
        )
        if result["changed"]:
            changes.append("provider/catalog")
        if result.get("gateway_restart_required"):
            notices.append("Restart this profile's gateway to apply the picker settings.")
        catalog = result["changes"][0]["local_catalog"]
        catalog_pending = catalog["models"] is None and state["local_catalog"] != "user"
        if state["local_catalog"] == "user":
            notices.append("Kept your catalog. Its contents determine the picker entries.")
    elif state["backend"] == "dots":
        notices.append("No managed gateway port. Setup keeps the current backend.")
    if not dry_run:
        mcp = update_codex_config(home, **options)
    warnings = [r["warning"] for r in ([mcp, result] if dots else [mcp]) if r.get("status") == "partial"]
    notices.extend(dict.fromkeys(warnings))
    if mcp["mcp_changed"]:
        changes.append("MCP")
    if not dots:
        changes.extend(mcp["provider_changes"])
        if mcp.get("provider_advice") and (mcp["mcp_changed"] or state["backend"] == "dots"):
            notices.append(mcp["provider_advice"])
    if mcp["switching"]:
        notices.append(mcp["switching"])
    docs = refresh(home, preview=dry_run, no_agents_md=no_agents_md)
    for key, item in docs.items():
        if item["problem"]:
            notices.append(f"{key}: {item['problem']}. Review the file and reconnect after repair.")
        if item["action"] != "none":
            label = "skill" if key.startswith("skills/") else key
            if label not in changes:
                changes.append(label)
    return {
        "changed": bool(changes),
        "status": "partial" if warnings else "no change" if not changes else "would update" if dry_run else "updated",
        "changes": changes,
        "dry_run": dry_run,
        "notices": notices,
        "backend": "dots" if dots else state["backend"],
        "signed_in": signed,
        "exposeMaxModels": dots and max_models,
        "catalog_pending": catalog_pending,
    }


def _fill_catalog(home: Path, auth: Any, port: int, max_models: bool) -> None:
    from .backend import DotsBackendClient
    from .catalog import catalog_url_exposes_hidden, read_home_config
    from .gateway import advertise_options

    with DotsBackendClient(auth) as backend:
        rows = backend.get_wham_models().get("models")
    if not rows:
        raise ValidationError("No model catalog available.")
    with config_lock(home):
        config = read_home_config(home)
        entry = config.get("model_providers", {}).get(DEFAULT_MODEL_PROVIDER_ID, {})
        if (
            config.get("model_provider") != DEFAULT_MODEL_PROVIDER_ID
            or ("model_catalog_json" in config and not is_managed_catalog(home, config["model_catalog_json"]))
            or _custom_credentials(entry)
            or entry.get("base_url") != f"http://127.0.0.1:{port}/v1"
        ):
            return
        hidden = catalog_url_exposes_hidden(entry)
        options = advertise_options(home)
        options["max_aliases"] = options["max_aliases"] and max_models
        models = ModelCatalog.advertise(rows, expose_hidden=hidden, home=home, **options)
        update_codex_provider_config(
            home,
            base_url=entry["base_url"],
            name=entry["name"],
            requires_openai_auth=entry["requires_openai_auth"],
            supports_websockets=entry.get("supports_websockets", False),
            expose_hidden_models=hidden,
            catalog_models=models,
            local_catalog=True,
        )


def _prepare_cloud(home: Path, auth: Any) -> None:
    from .asb import AsbClient
    from .cloud_worker_env import ensure_config, resolve, resolve_offline
    from .errors import BridgeError

    with AsbClient(auth) as asb:
        failed = []
        for offline in (True, False):
            try:
                outcome = ensure_config(asb, home, offline=offline)
                if not outcome:
                    raise ValidationError("Missing setup receipt. Run dot_bridge configuration show.")
                _, receipt = outcome
                if (
                    receipt.get("status") not in (None, "published")
                    or (not offline and receipt.get("verify", {}).get("ok") is not True)
                    or receipt.get("publication_pending")
                    or receipt.get("previous_cleanup")
                    or receipt.get("cleanup", {}).get("state", "released") != "released"
                ):
                    raise ValidationError(receipt.get("suggested_action") or "Check dot_bridge configuration verify.")
                selection = (resolve_offline if offline else resolve)(asb, home, use_cache=False)
                if selection.source == "fallback:base":
                    raise ValidationError("Selection unavailable. Check dot_bridge configuration show.")
            except (BridgeError, OSError) as exc:
                mode = "offline" if offline else "managed"
                message = (
                    str(exc) if isinstance(exc, BridgeError) else "Lookup failed. Run dot_bridge configuration show."
                )
                failed.append(f"{mode} setup failed. {message}")
        if failed:
            raise ValidationError("Cloud setup incomplete. " + " ".join(failed))


def _account_setup(
    home: Path, port: int | None, max_models: bool, *, background: bool, catalog_pending: bool, preview: bool = False
) -> str:
    """The account step's notice. `preview` returns the same notice without starting the background check."""
    from .auth import AuthManager, load_auth_file
    from .errors import AuthError
    from .gateway import _spawn_child, child_env

    try:
        account = load_auth_file(home).account_id
    except AuthError:
        return "Sign in first. Cloud setup will retry at launch or on first use."
    root = home / ".dot_bridge"
    stamp = root / "setup-cloud.json"
    key = hashlib.sha256(account.encode()).hexdigest()
    try:
        with stamp.open(encoding="utf8") as stream:
            last = json.load(stream)
            modified = os.fstat(stream.fileno()).st_mtime
    except (ValueError, OSError):
        last = None
    current = isinstance(last, dict) and last.get("account") == key
    from .cloud_worker_env import _snapshot_pending, build_spec
    from .env_access import Environments

    fingerprint = build_spec().fingerprint
    ready = (
        current
        and last.get("ready") is True
        and last.get("fingerprint") == fingerprint
        and not _snapshot_pending(home).exists()
        and not any(row.get("snapshot") for row in Environments(home, None, None).records().values())
    )
    if ready:
        ready = 0 <= dt.datetime.now(dt.UTC).timestamp() - modified < 86400
    if ready and not catalog_pending:
        return ""
    if not background:
        prefix = "Previous setup incomplete. Retrying" if current and not last.get("ready") else "Checking"
        notice = f"{prefix} cloud prerequisites{' and the model catalog' if catalog_pending else ''} in the background."
        if preview:
            return "The real run starts this step: " + notice
        argv = [sys.executable, "-P", "-m", "dot_bridge", "--codex-home", str(home), "setup-profile", "--background"]
        if catalog_pending and port:
            argv += ["--port", str(port)]
        if not max_models:
            argv.append("--no-max-models")
        _spawn_child(argv, subprocess.DEVNULL, child_env(home, None))
        return notice
    auth = AuthManager(home)
    try:
        if port and catalog_pending:
            _fill_catalog(home, auth, port, max_models)
    finally:
        if not ready:
            _atomic_write_text(stamp, json.dumps({"account": key, "ready": False}))
            _prepare_cloud(home, auth)
            if load_auth_file(home).account_id == account:
                _atomic_write_text(stamp, json.dumps({"account": key, "ready": True, "fingerprint": fingerprint}))
    return ""


def setup_profile(
    home: Path,
    *,
    tool_set: str = "workers",
    port: int | None = None,
    effort: str = "xhigh",
    max_models: bool = True,
    dry_run: bool = False,
    background: bool = False,
    no_agents_md=False,
) -> dict[str, Any]:
    """Serialize short local changes separately from the account's network work."""
    from .analytics import _ensure_private_dir

    home = home.expanduser().resolve()
    if port is not None and not 1024 <= port <= 65535:
        raise ValidationError("Expected a gateway port between 1024 and 65535.")
    if dry_run:
        # The same account step as the real run, as a notice only: nothing starts in the background.
        result = _setup_local(home, port, effort, max_models, True, tool_set, no_agents_md)
        notice = _account_setup(
            home, port, max_models, background=False, catalog_pending=result["catalog_pending"], preview=True
        )
        if notice:
            result["notices"].append(notice)
        return result
    if not background:
        # Refuse foreign commands even before creating the setup directory or lock.
        update_codex_config(home, tool_set=tool_set, default_effort=effort, preserve_settings=True, dry_run=True)
    root = home / ".dot_bridge"
    _ensure_private_dir(root)
    if background:
        try:
            with FileLock(root / "setup-cloud.lock", timeout=0):
                _account_setup(home, port, max_models, background=True, catalog_pending=bool(port))
        except Timeout:
            return {"busy": True}
        return {"busy": False}
    with config_lock(home):
        result = _setup_local(home, port, effort, max_models, False, tool_set, no_agents_md)
        notice = _account_setup(home, port, max_models, background=False, catalog_pending=result["catalog_pending"])
        if notice:
            result["notices"].append(notice)
        return result


def install_launchers(
    *,
    dest_dir: str | Path | None = None,
    root: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Install dot_bridge shims into ~/bin (or dest_dir) without modifying PATH."""
    src_root = (root or project_root()).resolve()
    target_dir = Path(dest_dir).expanduser().resolve() if dest_dir else (Path.home() / "bin").resolve()

    for folder in (target_dir, *target_dir.parents):
        if folder.exists() and not folder.is_dir():
            raise ValidationError(
                f"{folder} blocks the launcher directory. Run dot_bridge install --dest with a directory."
            )

    if target_dir == src_root or (target_dir.exists() and target_dir.samefile(src_root)):
        raise ValidationError("Choose a launcher destination outside the source directory.")

    sh_src = src_root / "dot_bridge"
    cmd_src = src_root / "dot_bridge.cmd"
    ps1_src = src_root / "dot_bridge.ps1"
    if root is None and not CHECKOUT:
        sh_src = cmd_src = ps1_src = installed_command()

    cmd_str = str(cmd_src)
    if _CMD_UNSAFE_RE.search(cmd_str):
        raise ValidationError(
            f"Checkout path contains characters unsafe for cmd.exe shims (quotes, %, or control chars): {cmd_str}"
        )

    # `sh <launcher>` rather than exec-ing it: a checkout whose launcher lost its x bit
    # (an archive, a copy, a core.fileMode=false clone) still runs. The shim itself is
    # written 0755 before it appears under its name.
    interpreter = "/bin/sh " if root is not None or CHECKOUT else ""
    sh_shim = f'#!/bin/sh\nexec {interpreter}{shlex.quote(str(sh_src))} "$@"\n'

    # Non-ASCII cmd path switches code page to UTF-8 so cmd.exe resolves Unicode paths reliably.
    if cmd_str.isascii():
        cmd_bytes = f'@"{cmd_str}" %*\r\n'.encode("ascii")
    else:
        cmd_bytes = f'@echo off\r\nchcp 65001 >nul\r\n@"{cmd_str}" %*\r\n'.encode()

    # PowerShell single-quoted string escapes `'` as `''`; non-ASCII gets UTF-8 BOM for PS 5.1 compatibility.
    ps1_escaped = str(ps1_src).replace("'", "''")
    ps1_text = f"& '{ps1_escaped}' @args\r\nexit $LASTEXITCODE\r\n"
    ps1_bytes = ps1_text.encode("ascii") if ps1_text.isascii() else ps1_text.encode("utf-8-sig")

    installed: list[str] = []
    creates_folder = not target_dir.is_dir()
    if not dry_run:
        make_directory(target_dir, parents=True, exist_ok=True)

    changed = False

    def install(name: str, content: bytes, mode: int | None = None) -> None:
        nonlocal changed
        path = target_dir / name
        installed.append(str(path))
        if (
            path.is_file()
            and path.read_bytes() == content
            and (mode is None or os.name == "nt" or os.access(path, os.X_OK))
        ):
            return
        changed = True
        if not dry_run:
            _atomic_write_bytes(path, content, mode=mode)

    install("dot_bridge", sh_shim.encode(), SHIM_MODE)
    install("dot_bridge.cmd", cmd_bytes)
    install("dot_bridge.ps1", ps1_bytes)

    # Plane 3 Local Work executor shims (`dot_executor*` -> `dot_bridge exec wrap -- <args>`).
    ex_sh_shim = f'#!/bin/sh\nexec {interpreter}{shlex.quote(str(sh_src))} exec wrap -- "$@"\n'
    if cmd_str.isascii():
        ex_cmd_bytes = f'@"{cmd_str}" exec wrap -- %*\r\n'.encode("ascii")
    else:
        ex_cmd_bytes = f'@echo off\r\nchcp 65001 >nul\r\n@"{cmd_str}" exec wrap -- %*\r\n'.encode()
    ex_ps1_text = f"& '{ps1_escaped}' exec wrap -- @args\r\nexit $LASTEXITCODE\r\n"
    ex_ps1_bytes = ex_ps1_text.encode("ascii") if ex_ps1_text.isascii() else ex_ps1_text.encode("utf-8-sig")

    install("dot_executor", ex_sh_shim.encode(), SHIM_MODE)
    install("dot_executor.cmd", ex_cmd_bytes)
    install("dot_executor.ps1", ex_ps1_bytes)

    return {
        "changed": changed,
        "status": "no change" if not changed else "would install" if dry_run else "installed",
        "dest_dir": str(target_dir),
        "creates_folder": creates_folder,
        "source_root": str(src_root),
        "installed": installed,
        "path_modified": False,
        "dry_run": dry_run,
    }


def _validate_provider_id(provider_id: str) -> str:
    clean = (provider_id or "").strip()
    if not _PROVIDER_ID_RE.fullmatch(clean) or clean.lower() == "openai":
        raise ValidationError(
            f"Invalid provider_id {provider_id!r}; expected 1-64 chars matching [A-Za-z0-9_-] and not 'openai'."
        )
    return clean


def _provider_url(url: str, field: str):
    try:
        parts = urlsplit(url)
        if (
            parts.scheme in ("http", "https")
            and parts.hostname
            and parts.username is None
            and parts.port != 0
            and "\\" not in parts.netloc
            and not any(c.isspace() for c in url)
        ):
            return parts
    except ValueError:
        pass
    raise ValidationError(f"{field} must be an absolute http(s) URL without embedded credentials.")


def managed_usage_matches(entry: dict[str, Any], base: str) -> bool:
    if "usage_url" not in entry:
        return True
    url = entry["usage_url"]
    if not isinstance(url, str):
        return False
    try:
        usage = _provider_url(url, "usage_url")
        origin = urlsplit(base)
        return (usage.scheme, usage.netloc) == (origin.scheme, origin.netloc)
    except ValidationError:
        return False


def public_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return _provider_url(value, "URL")._replace(query="", fragment="").geturl()
    except ValidationError:
        return "<redacted>"


def build_model_provider_entry(
    *,
    name: str = DEFAULT_MODEL_PROVIDER_NAME,
    base_url: str = "http://127.0.0.1:18426/v1",
    model_catalog_url: str | None = None,
    env_key: str | None = DEFAULT_MODEL_PROVIDER_ENV_KEY,
    bearer_token: str | None = None,
    requires_openai_auth: bool = False,
    supports_websockets: bool = False,
    expose_hidden_models: bool = False,
    usage_url: str | bool | None = None,
) -> dict[str, Any]:
    """The provider table. `usage_url`: None adds the gateway usage route in own-token mode (no
    requires_openai_auth, an env_key or bearer token), False never adds one, a string is used as given."""
    clean_base = base_url.strip().rstrip("/")
    _provider_url(clean_base, "base_url")
    catalog = (model_catalog_url or f"{clean_base}/codex/models").strip()
    _provider_url(catalog, "model_catalog_url")
    if expose_hidden_models:
        if "?" in catalog or "#" in catalog:
            raise ValidationError("Use a query-free catalog URL with --expose-hidden-models.")
        catalog = catalog.rstrip("/") + "/all"
    entry: dict[str, Any] = {
        "name": name.strip() or DEFAULT_MODEL_PROVIDER_NAME,
        "base_url": clean_base,
        "model_catalog_url": catalog,
        **PROVIDER_RETRIES,
        "wire_api": "responses",
        "requires_openai_auth": bool(requires_openai_auth),
        "supports_websockets": bool(supports_websockets),
    }
    if bearer_token and bearer_token.strip():
        entry["experimental_bearer_token"] = bearer_token.strip()
    elif requires_openai_auth and env_key in (None, DEFAULT_MODEL_PROVIDER_ENV_KEY):
        # Codex sends its ChatGPT bearer to both routes. Never redirect it to a custom origin.
        if not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost):[0-9]+/v1", clean_base) or catalog not in (
            clean_base + "/codex/models",
            clean_base + "/codex/models/all",
        ):
            raise ValidationError("Signed-in provider authentication requires matching loopback gateway URLs.")
    elif env_key and env_key.strip():
        entry["env_key"] = env_key.strip()
    own_token = "experimental_bearer_token" in entry or "env_key" in entry
    if isinstance(usage_url, str):
        usage = usage_url.strip()
        _provider_url(usage, "usage_url")
        if requires_openai_auth or not own_token:
            # Measured on codex 0.177.4: "usage_url requires a custom provider with its own authentication".
            raise ValidationError(
                "usage_url needs own-token mode: an env_key or bearer token and no --requires-openai-auth."
            )
        entry["usage_url"] = usage
    elif usage_url is None and own_token and not requires_openai_auth:
        entry["usage_url"] = clean_base + USAGE_ROUTE
    return entry


def _root_provider(text: str, provider: str | None) -> str:
    """Replace a root key in place, or insert before the next table's leading comments."""
    nl = _dominant_newline(text)
    lines = text.splitlines(keepends=True)
    value = tomli_w.dumps({"model_provider": provider}).strip() if provider is not None else ""
    end = 0
    for index, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        header = _TABLE_HEADER_RE.match(line)
        key = _TOP_MODEL_PROVIDER_RE.match(line)
        if header or key:
            try:
                tomllib.loads("".join(lines[:index]))
            except tomllib.TOMLDecodeError:
                # A header-shaped line inside a multiline value.
                end = index + 1
                continue
            if header:
                break
            if value:
                # Preserve quoting of the key, spacing and inline comments.
                match = re.fullmatch(
                    r"""(\s*)(?:"(?:[^"\\]|\\.)*"|'[^']*')([ \t]*(?:#[^\r\n]*)?\r?\n?)""", line[key.end() :]
                )
                if match:
                    lines[index] = line[: key.end()] + match[1] + value.split(" = ", 1)[1] + match[2]
                else:
                    lines[index] = value + nl
            else:
                del lines[index]
            return "".join(lines)
        end = index + 1
    if value:
        if end and not lines[end - 1].endswith("\n"):
            lines[end - 1] += nl
        lines.insert(end, value + nl)
    return "".join(lines)


def _splice_provider_toml(
    original_text: str,
    *,
    provider_id: str,
    entry: dict[str, Any] | None,
    set_default: bool,
    clear_default: bool,
) -> str:
    """Insert, replace, or remove [model_providers.<id>] and top-level model_provider."""
    if set_default or clear_default:
        original_text = _root_provider(original_text, provider_id if set_default else None)
    lines = original_text.splitlines(keepends=True)
    new_lines: list[str] = []
    skip = False
    replaced_section = False
    nl = _dominant_newline(original_text)
    section_block = (
        _with_newline(tomli_w.dumps({"model_providers": {provider_id: entry}}).strip() + "\n", nl)
        if entry is not None
        else ""
    )

    for line in lines:
        m = _TABLE_HEADER_RE.match(line)
        if m:
            if _matches_header(m.group(1), "model_providers", provider_id):
                if not replaced_section and entry is not None:
                    new_lines.append(section_block)
                    replaced_section = True
                skip = True
                continue
            skip = False
        if skip:
            continue
        new_lines.append(line)

    if entry is not None and not replaced_section:
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines[-1] = new_lines[-1] + nl
        if new_lines and new_lines[-1].strip() != "":
            new_lines.append(nl)
        new_lines.append(section_block)

    return "".join(new_lines)


@config_writer
def update_codex_provider_config(
    codex_home: Path,
    *,
    provider_id: str = DEFAULT_MODEL_PROVIDER_ID,
    name: str | None = None,
    base_url: str = "http://127.0.0.1:18426/v1",
    model_catalog_url: str | None = None,
    env_key: str | None = DEFAULT_MODEL_PROVIDER_ENV_KEY,
    own_env_key: bool = False,
    bearer_token: str | None = None,
    requires_openai_auth: bool = False,
    supports_websockets: bool = False,
    expose_hidden_models: bool = False,
    local_catalog: bool | None = None,
    usage_url: str | bool | None = None,
    catalog_models: list[dict[str, Any]] | None = None,
    set_default: bool = False,
    uninstall: bool = False,
    dry_run: bool = False,
    _plan: dict | None = None,
) -> dict[str, Any]:
    """Safely wire or remove [model_providers.<id>] in `$CODEX_HOME/config.toml`.

    `local_catalog`: None (the default) writes the managed `model_catalog_json` whenever this provider
    is the default, and skips it with a note when a user-owned one exists or no catalog rows are known
    yet; True insists (refusing either case); False never writes one. `catalog_models` are the exact
    rows to write (the gateway's catalog route); otherwise `models_cache.json` is advertised the way
    the gateway would (`catalog_rows_for_home`). `usage_url`: see build_model_provider_entry.
    """
    pid = _validate_provider_id(provider_id)
    resolved_home = codex_home.expanduser().resolve()
    config_path = registered_path(resolved_home, "H/config.toml")
    settings = SettingsFile(config_path)
    existed = config_path.is_file()
    original_text = ""
    bom = False
    data: dict[str, Any] = {}
    if existed:
        try:
            original_text, bom = _read_config_text(config_path)
            data = parse_toml(original_text)
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ValidationError(f"Could not parse {config_path}: {exc}") from exc

    providers = data.get("model_providers")
    if providers is not None and not isinstance(providers, dict):
        raise ValidationError(f"Expected [model_providers] table in {config_path}, found {type(providers).__name__}.")
    providers_dict = providers if isinstance(providers, dict) else {}
    cur_default = data.get("model_provider")

    if uninstall:
        existed_entry = pid in providers_dict
        clear_default = cur_default == pid
        changed = existed_entry or clear_default
        desired: dict[str, Any] | None = None
        effective_set_default = False
    else:
        previous = providers_dict.get(pid)
        desired = build_model_provider_entry(
            name=name or DEFAULT_MODEL_PROVIDER_NAME,
            base_url=base_url,
            model_catalog_url=model_catalog_url,
            env_key=env_key,
            bearer_token=bearer_token,
            requires_openai_auth=requires_openai_auth,
            supports_websockets=supports_websockets,
            expose_hidden_models=expose_hidden_models,
            usage_url=usage_url,
        )
        if (
            pid == DEFAULT_MODEL_PROVIDER_ID
            and not own_env_key
            and desired.get("env_key") == DEFAULT_MODEL_PROVIDER_ENV_KEY
            and not requires_openai_auth
            and re.fullmatch(r"http://127[.]0[.]0[.]1:[0-9]+/v1", desired["base_url"])
            and desired["model_catalog_url"]
            in (desired["base_url"] + "/codex/models", desired["base_url"] + "/codex/models/all")
        ):
            if not managed_usage_matches(desired, desired["base_url"]):
                raise ValidationError("Managed usage_url must use the gateway's loopback host and port.")
            desired.pop("env_key")
            desired["auth"] = managed_auth(resolved_home)
        public_keys = desired.keys()
        if isinstance(previous, dict):
            # Profile setup passes the stored label explicitly. Keep it byte-for-byte on refresh.
            previous_name = previous.get("name")
            if isinstance(previous_name, str) and previous_name.strip() and name in (None, previous_name):
                desired["name"] = (
                    DEFAULT_MODEL_PROVIDER_NAME
                    if pid == DEFAULT_MODEL_PROVIDER_ID and _legacy_provider_label(previous, resolved_home)
                    else previous_name
                )
            for key in PROVIDER_RETRIES:
                if key in previous:
                    desired[key] = previous[key]
            if "auth" in desired:
                desired["auth"] = _repinned_auth(previous, resolved_home) or desired["auth"]
            # Keep user options (timeouts, retries, headers) outside the managed auth and routing keys.
            managed = {"auth", "env_key", "experimental_bearer_token", "usage_url"}
            desired = {**{k: v for k, v in previous.items() if k not in managed}, **desired}
        effective_set_default = bool(set_default)
        clear_default = False
        changed = providers_dict.get(pid) != desired or (effective_set_default and cur_default != pid)

    rendered = original_text
    if changed:
        candidate = _splice_provider_toml(
            original_text,
            provider_id=pid,
            entry=desired,
            set_default=effective_set_default,
            clear_default=clear_default,
        )
        expected = dict(data)
        updated_provs = dict(providers_dict)
        if uninstall:
            updated_provs.pop(pid, None)
            if clear_default:
                expected.pop("model_provider", None)
        else:
            updated_provs[pid] = desired
            if effective_set_default:
                expected["model_provider"] = pid
        if updated_provs:
            expected["model_providers"] = updated_provs
        else:
            expected.pop("model_providers", None)
        rendered = _verified_splice(candidate, expected, original_text)

    catalog_path = local_catalog_path(resolved_home)
    catalog_data = None
    catalog_changed = False
    catalog_note: str | None = None
    configured_catalog = data.get("model_catalog_json")
    owned = is_managed_catalog(resolved_home, configured_catalog)
    is_default = not uninstall and (effective_set_default or cur_default == pid)
    explicit = local_catalog is True
    want_catalog = not uninstall and local_catalog is not False and (explicit or is_default)
    if want_catalog:
        if not is_default:
            raise ValidationError("--local-catalog requires this provider as the default.")
        if configured_catalog is not None and not owned:
            if explicit:
                raise ValidationError("An existing model_catalog_json belongs to the user.")
            catalog_note = "kept the user's own model_catalog_json; the ChatGPT Desktop picker shows that file"
        else:
            rows = catalog_models if catalog_models else catalog_rows_for_home(resolved_home, expose_hidden_models)
            if not rows:
                if explicit:
                    raise ValidationError("No usable models_cache.json in the selected home.")
                catalog_note = (
                    "no catalog rows yet (no models_cache.json and no running gateway); run `dot_bridge use dots` "
                    "or install-provider again once the gateway has served its catalog"
                )
            else:
                catalog_data = json.dumps({"models": rows}, ensure_ascii=False)
                try:
                    catalog_changed = read_shared(catalog_path) != catalog_data
                except (OSError, UnicodeDecodeError):
                    catalog_changed = True
                if not owned:
                    setting = tomli_w.dumps({"model_catalog_json": str(catalog_path)})
                    rendered = _with_newline(setting, _dominant_newline(original_text)) + rendered
                    changed = True
    elif uninstall and owned and clear_default:
        rendered = _drop_top_level_key(rendered, "model_catalog_json")
    parsed = tomllib.loads(rendered)
    if _plan is not None:
        _plan.update(parsed)
    config_changed = changed
    backup_path: Path | None = None
    if not dry_run:
        if changed:
            backup_path = _tracked_backup(resolved_home, config_path)
        catalog_backup = None
        if catalog_changed and catalog_data is not None:
            catalog_backup = _tracked_backup(resolved_home, catalog_path)
            _atomic_write_text(catalog_path, catalog_data)
        if changed:
            _write_config_text(settings, rendered, bom=bom, original=original_text if existed else None)
        maintenance = _post_commit_rotation(resolved_home, backup_path, catalog_backup)
    changed = changed or catalog_changed

    safe_entry = {key: desired[key] for key in public_keys} if desired is not None else None
    if safe_entry:
        for key in ("base_url", "model_catalog_url", "usage_url"):
            if key in safe_entry:
                safe_entry[key] = public_url(safe_entry[key])
    if safe_entry and "experimental_bearer_token" in safe_entry:
        safe_entry["experimental_bearer_token"] = "<redacted>"

    return {
        "codex_home": str(resolved_home),
        "config_path": str(config_path),
        "provider_id": pid,
        **(maintenance if not dry_run else {}),
        "changed": changed,
        "dry_run": dry_run,
        "action": "uninstall" if uninstall else "install",
        "config_changed": config_changed,
        "catalog_changed": catalog_changed,
        "set_default": effective_set_default if not uninstall else False,
        "backup_path": str(backup_path) if backup_path else None,
        "entry": safe_entry,
        "local_catalog": {
            "path": str(catalog_path),
            "configured": owned or (catalog_data is not None and not uninstall),
            "written": bool(catalog_changed and catalog_data is not None and not dry_run),
            "models": None if catalog_data is None else len(json.loads(catalog_data)["models"]),
            **({"note": catalog_note} if catalog_note else {}),
        },
    }


def _drop_top_level_key(text: str, key: str) -> str:
    """Remove one top-level `key = ...` line (before the first table), keeping everything else."""
    expected = tomllib.loads(text)
    if key not in expected:
        return text
    del expected[key]
    lines = text.splitlines(keepends=True)
    pattern = re.compile(rf"""^\s*(?:{re.escape(key)}|"{re.escape(key)}"|'{re.escape(key)}')\s*=""")
    for i, line in enumerate(lines):
        if _TABLE_HEADER_RE.match(line):
            break
        if pattern.match(line):
            del lines[i]
            break
    return _verified_splice("".join(lines), expected, text)


def set_profile_defaults(codex_home, *, model=None, effort=None, reset=None, dry_run=False, discover=None):
    """Change only the two Codex client defaults under the ordinary profile write lock."""
    from .asb import known_efforts
    from .model_health import valid_model

    reset_keys = {
        "model": {"model"},
        "effort": {"model_reasoning_effort"},
        "both": {"model", "model_reasoning_effort"},
        None: set(),
    }
    if reset not in reset_keys:
        raise ValidationError("Choose --reset model, effort or both.")
    clearing = reset_keys[reset]
    if ("model" in clearing and model is not None) or ("model_reasoning_effort" in clearing and effort is not None):
        raise ValidationError("Choose one operation per field: set or reset.")
    if model is not None and not valid_model(model):
        raise ValidationError("Supply a model slug with --model.")
    if effort is not None and effort not in known_efforts():
        raise ValidationError("Choose --effort from " + ", ".join(sorted(known_efforts())))
    from .model_cli import default_model_evidence

    # Verify before taking the config writer lock. Preview and commit use the same validation.
    evidence = default_model_evidence(codex_home, model, discover) if model is not None else {}
    return dict(
        _write_profile_defaults(codex_home, model=model, effort=effort, clearing=clearing, dry_run=dry_run), **evidence
    )


@config_writer
def _write_profile_defaults(codex_home, *, model, effort, clearing, dry_run):
    path = registered_path(codex_home, "H/config.toml")
    settings = SettingsFile(path)
    existed = path.is_file()
    original, bom = _read_config_text(path) if existed else ("", False)
    try:
        expected = parse_toml(original)
    except tomllib.TOMLDecodeError as exc:
        raise ValidationError("Cannot read profile config.toml.") from exc
    rendered = original
    for key, value in (("model", model), ("model_reasoning_effort", effort)):
        if (value is None and key not in clearing) or expected.get(key) == value:
            continue
        rendered = _drop_top_level_key(rendered, key)
        if key in clearing:
            expected.pop(key, None)
        else:
            expected[key] = value
            rendered = f"{key} = {json.dumps(value)}\n" + rendered
    rendered = _verified_splice(rendered, expected, original)
    changed = rendered != original
    maintenance = {}
    if changed and not dry_run:
        backup = _tracked_backup(codex_home, path)
        _write_config_text(settings, rendered, bom=bom, original=original if existed else None)
        maintenance = _post_commit_rotation(codex_home, backup)
    return dict(
        maintenance,
        model=expected.get("model"),
        effort=expected.get("model_reasoning_effort"),
        changed=changed,
        dry_run=dry_run,
    )


def catalog_rows_for_home(
    home: Path, expose_hidden: bool = False, *, max_models: bool | None = None
) -> list[dict[str, Any]]:
    """`models_cache.json` advertised exactly as this home's gateway would serve it.

    The plane, default window and cloud aliases come from the managed gateway's recorded settings
    (gateway defaults when it never ran). Advertising rebuilds any aliases already in the cache.
    """
    from .gateway import advertise_options

    rows = cached_models(home)
    if not rows:
        return []
    options = advertise_options(home)
    if max_models is not None:
        options["max_aliases"] = max_models
    return ModelCatalog.advertise(rows, expose_hidden=expose_hidden, home=home, **options)


@config_writer
def switch_default_provider(
    codex_home: Path,
    provider_id: str | None,
    *,
    drop_managed_catalog: bool = False,
    _plan: dict | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Set (or, with None, remove) the top-level `model_provider`; optionally drop the managed
    `model_catalog_json`. Comments, tables and every other setting are kept; a backup precedes a write."""
    resolved_home = codex_home.expanduser().resolve()
    config_path = registered_path(resolved_home, "H/config.toml")
    settings = SettingsFile(config_path)
    existed = config_path.is_file()
    original_text, bom = _read_config_text(config_path) if existed else ("", False)
    try:
        data = parse_toml(original_text)
    except tomllib.TOMLDecodeError as exc:
        raise ValidationError(f"Could not parse {config_path}: {exc}") from exc
    rendered = original_text
    if data.get("model_provider") != provider_id:
        rendered = _root_provider(original_text, provider_id)
    expected = dict(data)
    if provider_id is None:
        expected.pop("model_provider", None)
    else:
        expected["model_provider"] = provider_id
    rendered = _verified_splice(rendered, expected, original_text)
    if drop_managed_catalog and is_managed_catalog(resolved_home, data.get("model_catalog_json")):
        rendered = _drop_top_level_key(rendered, "model_catalog_json")
    changed = rendered != original_text
    if _plan is not None:
        _plan.update(tomllib.loads(rendered))
    backup_path = None
    if changed and not dry_run:
        backup_path = _tracked_backup(resolved_home, config_path)
        _write_config_text(settings, rendered, bom=bom, original=original_text if existed else None)
        maintenance = _post_commit_rotation(resolved_home, backup_path)
    return {
        **(maintenance if changed and not dry_run else {}),
        "config_path": str(config_path),
        "changed": changed,
        "dry_run": dry_run,
        "model_provider": provider_id or "openai",
        "backup_path": str(backup_path) if backup_path else None,
    }


def install_provider_for_targets(
    *,
    codex_home: Path | None = None,
    profile_name: str | None = None,
    all_profiles: bool = False,
    config_path: Path | None = None,
    provider_id: str = DEFAULT_MODEL_PROVIDER_ID,
    name: str | None = None,
    base_url: str = "http://127.0.0.1:18426/v1",
    model_catalog_url: str | None = None,
    env_key: str | None = DEFAULT_MODEL_PROVIDER_ENV_KEY,
    own_env_key: bool = False,
    bearer_token: str | None = None,
    requires_openai_auth: bool = False,
    supports_websockets: bool = False,
    expose_hidden_models: bool = False,
    local_catalog: bool | None = None,
    usage_url: str | bool | None = None,
    set_default: bool = False,
    uninstall: bool = False,
    dry_run: bool = False,
    env: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    targets: list[tuple[str, Path]] = []
    if all_profiles:
        discovered = discover_profiles(config_path, require_config_exists=config_path is not None)
        seen: set[str] = set()
        for prof in discovered:
            key = os.path.normcase(str(prof.codex_home.resolve()))
            if key in seen:
                continue
            seen.add(key)
            targets.append((prof.name, prof.codex_home))
    else:
        pctx = resolve_profile(
            codex_home=codex_home,
            profile=profile_name,
            require_existing_codex_home=True,
            config_path=config_path,
            env=env,
        )
        targets.append((pctx.name, pctx.codex_home))

    from .gateway import _saved_settings, port_note, provider_port

    results: list[dict[str, Any]] = []
    endpoints: dict[Path, str] = {}
    moved: dict[Path, bool] = {}
    base = base_url.strip().rstrip("/")
    managed = (
        not uninstall
        and provider_id == DEFAULT_MODEL_PROVIDER_ID
        and not own_env_key
        and not bearer_token
        and (env_key == DEFAULT_MODEL_PROVIDER_ENV_KEY or (requires_openai_auth and not env_key))
        and re.fullmatch(r"http://127[.]0[.]0[.]1:[0-9]+/v1", base)
        and model_catalog_url in (None, base + "/codex/models", base + "/codex/models/all")
    )
    with ExitStack() as locks:
        if managed:
            ordered = sorted((home for _, home in targets), key=lambda home: str(home.resolve()).casefold())
            if not dry_run:
                for home in ordered:
                    locks.enter_context(config_lock(home))
            for home in ordered:
                port = urlsplit(base).port
                if all_profiles:
                    port = _saved_settings(home).get("port", port)
                endpoint = f"http://127.0.0.1:{port}/v1"
                if endpoint in endpoints.values():
                    raise ValidationError("Managed profiles need distinct gateway ports. Set up each home first.")
                if endpoint != base and (model_catalog_url or isinstance(usage_url, str)):
                    raise ValidationError("Use default catalog and usage URLs for multiple gateway ports.")
                endpoints[home] = endpoint
                with provider_port(home, port, dry_run=True, check_port=True, busy_ok=dry_run):
                    pass
        for prof_name, home in targets:
            with ExitStack() as move:
                if home in endpoints:
                    moved[home] = move.enter_context(
                        provider_port(
                            home,
                            urlsplit(endpoints[home]).port,
                            dry_run=dry_run,
                            check_port=True,
                            busy_ok=dry_run,
                        )
                    )
                res = update_codex_provider_config(
                    home,
                    provider_id=provider_id,
                    name=name,
                    base_url=endpoints.get(home, base_url),
                    model_catalog_url=model_catalog_url,
                    env_key=env_key,
                    own_env_key=own_env_key,
                    bearer_token=bearer_token,
                    requires_openai_auth=requires_openai_auth,
                    supports_websockets=supports_websockets,
                    expose_hidden_models=expose_hidden_models,
                    local_catalog=local_catalog,
                    usage_url=usage_url,
                    set_default=set_default,
                    uninstall=uninstall,
                    dry_run=dry_run,
                )
                res["changed"] |= moved.get(home, False)
                if dry_run and home in endpoints and (note := port_note(home, urlsplit(endpoints[home]).port)):
                    res["warning"] = note
                res["profile"] = "explicit-home" if codex_home and not all_profiles else prof_name
                results.append(res)
    return results
