# SPDX-License-Identifier: 0BSD
"""Codex checkout paths and explicit Claude host targets. Never infer a Dot profile from a Claude directory."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


from .profile_locks import FileLock
from .profile_paths import make_directory
from .fileio import SettingsFile, read_shared, read_shared_bytes
from .agent_spec import SKILL_PATH as SKILL
from .distribution import CHECKOUT
from .errors import ValidationError
from .settings_text import check_nesting, json_text, same
from .install_mcp import (
    BARE_LAUNCHERS,
    MCP_SERVER_NAME,
    _atomic_write_text,
    _backup_file,
    _configured_tool_set,
    build_mcp_server_entry,
    inspect_server,
    launcher_directory,
    without_old_tool_set,
)
from .native_exe import windows_image_problem
from .registry import process as bridge_env

# Written beside a Claude config at first install: what the document looked like before
# the installer touched it, so uninstall can return it to that shape.
INSTALL_RECORD_SUFFIX = ".dot_bridge-install.json"
INSTALL_RECORD_VERSION = 1
_BACKUP_NAME_RE = re.compile(r"^[^\\/:]+\.dot_bridge-backup-\d{8}T\d{6}Z(?:-\d+)?$")


def checkout_moves(plan, source_root):
    """Group selected homes by previous checkout, even when the old launcher is gone."""
    from .desktop import _provider_entry, read_config_strict
    from .install_mcp import DEFAULT_MODEL_PROVIDER_ID, migrated_provider, update_codex_config

    if not isinstance(plan, dict) or not all(
        Path(home).is_absolute() and isinstance(g, bool) for home, g in plan.items()
    ):
        raise ValidationError("Expected a map from absolute Codex homes to gateway flags.")
    counts = {}
    for home, gateway in plan.items():
        update_codex_config(Path(home), preserve_settings=True, dry_run=True)
        config = read_config_strict(Path(home))
        servers = config.get("mcp_servers")
        entries = [servers.get(MCP_SERVER_NAME)] if isinstance(servers, dict) else []
        active = config.get("model_provider", DEFAULT_MODEL_PROVIDER_ID if gateway else None)
        if active == DEFAULT_MODEL_PROVIDER_ID and migrated_provider(config, Path(home)):
            entries.append(_provider_entry(config).get("auth"))
        previous = set()
        for entry in entries:
            if isinstance(entry, dict) and (directory := launcher_directory(entry.get("command"))):
                previous.add(directory)
        for source in previous - {source_root}:
            counts[source] = counts.get(source, 0) + 1
    return [
        {"source": str(source), "destination": str(source_root), "count": count}
        for source, count in sorted(counts.items())
    ]


def claude_host_dir(target, config_dir, desktop_dir):
    """One folder per target. Returns (folder, deprecations).

    --claude-desktop-dir names the Chat-tab folder (the one Edit Config opens in Claude Desktop).
    --claude-config-dir names a Claude Code folder; for the Chat tab it is a deprecated alias.
    """
    notes = []
    if target == "claude-desktop":
        if config_dir and desktop_dir and Path(config_dir).expanduser() != Path(desktop_dir).expanduser():
            raise ValidationError("--claude-config-dir and --claude-desktop-dir disagree. Use --claude-desktop-dir.")
        if config_dir and not desktop_dir:
            notes.append("--claude-config-dir with --target claude-desktop is deprecated; use --claude-desktop-dir.")
        return desktop_dir or config_dir, notes
    if desktop_dir:
        raise ValidationError(
            "--claude-desktop-dir names the Chat-tab folder. Use --claude-config-dir for Claude Code."
        )
    return config_dir, notes


def claude_path(target, directory, scope="user"):
    if target == "claude-desktop":
        if scope != "user":
            raise ValidationError("Claude Desktop Chat uses user scope.")
        if not directory:
            raise ValidationError("Use --claude-desktop-dir with the folder opened by Edit Config in Claude Desktop.")
        return Path(directory).expanduser().resolve() / "claude_desktop_config.json"
    if scope == "project":
        return Path.cwd() / ".mcp.json"
    root = directory or bridge_env.get("CLAUDE_CONFIG_DIR")
    if root and Path(root).expanduser().resolve() != (Path.home() / ".claude").resolve():
        return Path(root).expanduser().resolve() / ".claude.json"
    return Path.home() / ".claude.json"


def _config(path, raw=None, *, exact_numbers=False):
    from decimal import Decimal

    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError
        return result

    try:
        doc = check_nesting(
            json.loads,
            (read_shared_bytes(SettingsFile(path).target) if raw is None else raw).decode("utf-8-sig"),
            object_pairs_hook=unique,
            parse_float=Decimal if exact_numbers else float,
            parse_int=Decimal if exact_numbers else int,
        )
        if not isinstance(doc, dict) or not isinstance(doc.get("mcpServers", {}), dict):
            raise ValueError
        return doc
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as exc:
        raise ValidationError("Cannot read Claude configuration. Preserve the original and check its JSON.") from exc


def _record_path(path, project=None):
    suffix = INSTALL_RECORD_SUFFIX
    if project:
        suffix += "." + hashlib.sha256(os.fsencode(project)).hexdigest()
    return path.with_name(path.name + suffix)


def _read_install_record(record_path):
    try:
        record = json.loads(read_shared(record_path))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ValidationError(f"Installer record {record_path.name} is unreadable. Check or remove it.") from exc
    backup = record.get("pre_install_backup") if isinstance(record, dict) else None
    if (
        not isinstance(record, dict)
        or record.get("version") != INSTALL_RECORD_VERSION
        or not all(isinstance(record.get(k), bool) for k in ("file_existed", "mcp_servers_existed", "final_newline"))
        or not (backup is None or (isinstance(backup, str) and _BACKUP_NAME_RE.match(backup)))
    ):
        raise ValidationError(f"Installer record {record_path.name} has an unknown shape or version.")
    return record


def _load_original(backup):
    try:
        return read_shared_bytes(backup), _config(backup)
    except (ValidationError, OSError):
        return None


def claude_entry(
    home, tool_set, default_effort=None, *, default_model=None, command=None, profiles=None, profile_config=None
):
    local = build_mcp_server_entry(
        home,
        command=command,
        tool_set=tool_set,
        default_effort=default_effort,
        default_model=default_model,
        profiles=profiles,
        profile_config=profile_config,
    )
    args = local["args"]
    if command or not CHECKOUT:
        return {"type": "stdio", "command": local["command"], "args": args}
    # Direct argv avoids a second Windows command parser for checkout batch files.
    return {"type": "stdio", "command": sys.executable, "args": ["-P", "-m", "dot_bridge", *args]}


def _claude_places(doc):
    """The MCP servers that a Claude file names and those that it turns off, for the user and for each project."""
    projects = doc.get("projects")
    places = {None: doc, **(projects if isinstance(projects, dict) else {})}
    for key, place in places.items():
        if isinstance(place, dict):
            servers = place.get("mcpServers")
            off = {
                setting
                for setting, names in place.items()
                if setting.startswith("disabled") and isinstance(names, list) and MCP_SERVER_NAME in names
            }
            yield key, servers if isinstance(servers, dict) else {}, off


def _entry_holds(found, asked):
    """The client may add a note of its own to our entry, but nothing that changes how the server runs."""
    if not isinstance(found, dict) or not isinstance(asked, dict):
        return same(found, asked)
    if not all(key in found and same(found[key], value) for key, value in asked.items()):
        return False
    added = {key: value for key, value in found.items() if key not in asked}
    changes = any(added.get(key) for key in ("type", "command", "args", "env", "cwd", "url", "headers", "disabled"))
    return not changes and added.get("enabled", True) is True


def _install_holds(found, asked):
    """Whether a file that the client wrote has our entry as asked, and still names every other server.

    How the client writes the other servers and its own settings is its matter and can change with each version."""
    now = {key: (servers, off) for key, servers, off in _claude_places(found)}
    before = {key: (servers, off) for key, servers, off in _claude_places(asked)}
    for key in now.keys() | before.keys():
        servers, off = now.get(key, ({}, set()))
        wanted, was_off = before.get(key, ({}, set()))
        if not _entry_holds(servers.get(MCP_SERVER_NAME), wanted.get(MCP_SERVER_NAME)):
            return False
        if off - was_off or wanted.keys() - servers.keys():
            return False
    return True


def _cli_version_key(folder):
    return tuple(int(x) if x.isdigit() else -1 for x in re.split(r"[.-]", folder.name))


def claude_desktop_cli(environ=None):
    """The newest Claude Code CLI bundled with the Claude desktop app on Windows, or None:
    %LOCALAPPDATA%/Claude*/<instance>/claude-code/<version>/<build>/claude.exe."""
    env = bridge_env if environ is None else environ
    local = (env.get("LOCALAPPDATA") or "").strip()
    if os.name != "nt" or not local:
        return None
    bundled = [p for p in Path(local).glob("Claude*/*/claude-code/*/*/claude.exe") if p.is_file()]
    return str(max(bundled, key=lambda p: _cli_version_key(p.parent.parent))) if bundled else None


def claude_candidate(explicit=None):
    """Discover without executing the client outside the caller's environment."""
    if explicit is not None:
        path, source = Path(explicit).expanduser().resolve(), "option"
    elif found := shutil.which("claude"):
        path, source = Path(found), "path"
        if path.is_file():
            path = path.absolute()
    elif found := claude_desktop_cli():
        path, source = Path(found).absolute(), "desktop"
    else:
        return None

    return path, source


def find_claude_cli(explicit=None):
    candidate = claude_candidate(explicit)
    if not candidate:
        return None
    path, source = candidate
    path = path.absolute()
    retry = "Retry install-mcp with --claude-cli PATH."
    if not path.is_file():
        raise ValidationError(f"Claude CLI path {path} is not a file. {retry}")
    if os.name == "nt":
        executable = path.suffix.lower() in {".exe", ".com", ".cmd", ".bat"}
    else:
        executable = os.access(path, os.X_OK)
    if not executable:
        raise ValidationError(f"Claude CLI file {path} is not executable. {retry}")

    # A permitted suffix or execute bit alone cannot tell us whether the OS can load the file.
    # On Windows, read the image header first: running a file that is not a Windows program
    # can open a modal "Unsupported 16-Bit Application" dialog on the user's desktop.
    if problem := windows_image_problem(path):
        raise ValidationError(
            f"The bridge cannot run {path} as the Claude CLI because the header check failed ({problem}). {retry}"
        )
    try:
        probe = subprocess.run(
            [str(path), "--version"],
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValidationError(f"{path} --version timed out after {exc.timeout} seconds. {retry}") from exc
    except OSError as exc:
        reason = "invalid executable format" if getattr(exc, "winerror", None) == 193 else exc.strerror
        raise ValidationError(f"The system cannot run {path} as the Claude CLI ({reason or exc}). {retry}") from exc
    if probe.returncode:
        raise ValidationError(f"{path} --version exited with status {probe.returncode}. {retry}")
    return {"path": str(path), "source": source}


def _check_cli_numbers(raw):
    """The external writer can round numbers before we get to verify its changes."""
    import math
    from decimal import Decimal, InvalidOperation

    def check(word):
        rounded = float(word)
        try:
            if (
                Decimal(word) == Decimal(str(rounded))
                and math.isfinite(rounded)
                and not (rounded == 0 and word.startswith("-"))
            ):
                return rounded
        except InvalidOperation:
            pass
        raise ValidationError(
            "The Claude CLI may change a JSON number. Review numeric precision before retrying install-mcp."
        )

    check_nesting(json.loads, raw, parse_int=check, parse_float=check, parse_constant=check)


def install_claude(
    ctx,
    target,
    directory,
    scope,
    tool_set,
    uninstall,
    dry_run,
    *,
    profiles=None,
    default_effort=None,
    default_model=None,
    claude_cli=None,
    existing_only=False,
    command=None,
):
    if profiles is not None:
        from .profiles import selected_profiles

        profiles = ",".join(selected_profiles(ctx, profiles))
    path = claude_path(target, directory, scope)
    settings = SettingsFile(path)
    home = ctx.codex_home
    out = {
        "target": target,
        "config_path": str(path),
        "profile": ctx.name,
        "codex_home": str(home),
        "scope": scope,
        "dry_run": dry_run,
        "backup_path": None,
        "action": "uninstall" if uninstall else "install",
        "restart_required": True,
    }

    def read_servers(doc):
        host = doc
        if scope == "local":
            projects = doc.get("projects", {})
            key = Path.cwd().as_posix()
            if not isinstance(projects, dict) or not isinstance(projects.get(key, {}), dict):
                raise ValidationError("Invalid Claude project settings. Check the project before retrying install-mcp.")
            host = projects.get(key, {})
        servers = host.get("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValidationError(
                "Invalid mcpServers configuration. Correct the Claude configuration before retrying install-mcp."
            )
        return servers

    def update():
        existed = settings.target.is_file()
        raw = read_shared_bytes(settings.target) if existed else b""
        settings.check(raw if existed else None)
        doc = _config(path, raw) if existed else {}
        servers = read_servers(doc)
        current = servers.get(MCP_SERVER_NAME)
        if existing_only and MCP_SERVER_NAME not in servers:
            raise ValidationError("The managed Claude entry was removed. Retry the update.")
        if MCP_SERVER_NAME in servers:
            if current is None:
                raise ValidationError(f"The dot_bridge launcher entry is null. Review {path} before retrying.")
            args = current.get("args") if isinstance(current, dict) else None
            if not isinstance(args, list) or not all(isinstance(a, str) for a in args) or "mcp" not in args:
                raise ValidationError("Another launcher owns this Claude entry. Check its configuration first.")
            if args[:3] == ["-P", "-m", "dot_bridge"]:
                args = args[3:]
            elif not launcher_directory(current.get("command")) and current.get("command") not in BARE_LAUNCHERS:
                raise ValidationError("Another launcher owns this Claude entry. Check its configuration first.")
            if (
                len(args) < 2
                or args[0] != "--codex-home"
                or not Path(args[1]).is_absolute()
                or Path(args[1]).resolve() != Path(home).resolve()
                or any(a.split("=")[0] == "--codex-home" for a in args[2:])
            ):
                raise ValidationError("Claude entry belongs to a different Codex home.")
        selected = tool_set or "workers"
        if current and not uninstall and tool_set is None:
            selected = _configured_tool_set(args[args.index("mcp") + 1 :], "workers")
            out["tool_set_reason"] = f"Keeping {selected} from the existing entry because --tool-set was omitted."
        entry = (
            None
            if uninstall
            else claude_entry(
                home,
                selected,
                default_effort,
                default_model=default_model,
                command=command,
                profiles=profiles,
                profile_config=ctx.config_path if profiles and ctx.config_path and ctx.config_path.is_file() else None,
            )
        )
        if current and entry is not None:
            # Host settings belong to the user even on an explicit reinstall.
            entry = {**current, **entry}
            if target == "claude-code" and not existing_only:
                generated = entry["args"]
                split = args.index("mcp")
                end = generated.index("mcp") + 1
                # Replace only the options supplied by this install. Keep the user's
                # global switches before mcp and server switches after it.
                replaced = {"--tool-set"}
                if default_effort is not None:
                    replaced.add("--default-effort")
                if default_model is not None:
                    replaced.add("--default-model")
                if profiles is not None:
                    replaced.update(("--profiles", "--config"))
                retained = []
                words = iter(args[split + 1 :])
                for word in words:
                    key, sep, _ = word.partition("=")
                    if key in replaced:
                        if not sep:
                            next(words, None)
                    else:
                        retained.append(word)
                entry["args"] = [*generated[: end - 1], *args[2:split], "mcp", *generated[end:], *retained]
            elif existing_only:
                entry["args"] = without_old_tool_set(args)
        out["entry"] = entry
        out["changed"] = entry != current
        # The dry run checks the same prerequisites as the real run.
        cli = (
            find_claude_cli(claude_cli) if target == "claude-code" and not (existing_only and scope == "user") else None
        )
        out["claude_cli"] = cli
        if out["changed"] and scope == "local":
            if not cli:
                raise ValidationError(
                    "Local scope requires the Claude CLI. Put `claude` on PATH or pass --claude-cli PATH."
                )
            if current and not uninstall:
                repair = (
                    f"dot_bridge --codex-home {_quote(home)} install-mcp --target claude-code "
                    f"--scope local --uninstall --claude-cli {_quote(cli['path'])}"
                )
                if directory or bridge_env.get("CLAUDE_CONFIG_DIR"):
                    repair += f" --claude-config-dir {_quote(directory or bridge_env.get('CLAUDE_CONFIG_DIR'))}"
                raise ValidationError(
                    f"Local entry already exists. Run `{repair}` in this project. Repeat install-mcp."
                )
        use_cli = cli and settings.target == path and (not current or uninstall)
        if use_cli and out["changed"] and raw:
            _check_cli_numbers(raw)
        if dry_run or not out["changed"]:
            return out
        project = Path.cwd().as_posix() if scope == "local" else None
        record_path = _record_path(path, project)
        record = _read_install_record(record_path)
        # Older installs have only a backup. Infer container ownership
        # without restoring old bytes over subsequent layout-only edits.
        legacy_original = None
        if uninstall and scope != "local" and record is None:
            candidates = [
                p for p in path.parent.glob(path.name + ".dot_bridge-backup-*") if p.is_file() and not p.is_symlink()
            ]
            if candidates:
                legacy_original = _load_original(max(candidates, key=lambda p: p.stat().st_mtime_ns))
        backup = _backup_file(path)
        out["backup_path"] = str(backup) if backup else None
        new_record = None
        host = doc
        projects_existed = "projects" in doc
        project_existed = project in doc.get("projects", {}) if project else False
        if project:
            host = doc.setdefault("projects", {}).setdefault(project, {})
        if not uninstall and current is None:
            new_record = {
                "version": INSTALL_RECORD_VERSION,
                "file_existed": existed,
                "mcp_servers_existed": "mcpServers" in host,
                "projects_existed": projects_existed,
                "project_existed": project_existed,
                "final_newline": raw.endswith(b"\n") if existed else True,
                "pre_install_backup": backup.name if backup else None,
            }
        if entry:
            host.setdefault("mcpServers", {})[MCP_SERVER_NAME] = entry
        else:
            servers.pop(MCP_SERVER_NAME, None)
        original = raw
        rendered = json_text(original, doc)
        if use_cli:
            settings.check(raw if existed else None)
            cli_command = [cli["path"], "mcp", "remove" if uninstall else "add-json", "--scope", scope, MCP_SERVER_NAME]
            if not uninstall:
                cli_command.append(json.dumps(entry))
            env = bridge_env.copy()
            folder = directory or env.get("CLAUDE_CONFIG_DIR")
            if folder:
                resolved = Path(folder).expanduser().resolve()
                if resolved == (Path.home() / ".claude").resolve():
                    env.pop("CLAUDE_CONFIG_DIR", None)
                else:
                    env["CLAUDE_CONFIG_DIR"] = str(resolved)
            try:
                subprocess.run(cli_command, env=env, check=True, capture_output=True, timeout=30)
            except (OSError, subprocess.SubprocessError) as exc:
                raise ValidationError("Claude MCP command failed. Check the selected scope and backup.") from exc
            # The CLI may reformat the file. Restore the original layout only
            # if it made exactly the requested change.
            existed = path.is_file()  # A client that did nothing leaves none.
            raw = read_shared_bytes(path) if existed else b"{}"
            # External writers may spell the same number as 1 or 1.0. Compare
            # exact numeric values before restoring the original tokens.
            found, asked = (_config(path, text, exact_numbers=True) for text in (raw, rendered.encode()))
            if not same(found, asked):
                if not _install_holds(found, asked):
                    raise ValidationError("Claude entry verification failed. Review the configuration before retrying.")
                # At its first start, or with the file of an older version, the client also writes and removes settings
                # of its own (MEASURED with 2.1.352). They belong to it, so they stay as it left them.
                doc = host = _config(path, raw)
                if project:
                    host = doc.setdefault("projects", {}).setdefault(project, {})
                servers = host.get("mcpServers", {})
                rendered = json_text(original, doc)

        if uninstall:
            # If a project replaced the entire file created by its CLI, only
            # the named entry is still known to be ours.
            if (
                project
                and record
                and not record["file_existed"]
                and record.get("installed_sha256") != hashlib.sha256(original).hexdigest()
            ):
                record = None
            created_servers = (
                not record["mcp_servers_existed"]
                if record
                else legacy_original is not None and "mcpServers" not in legacy_original[1]
            )
            if created_servers and not servers:
                host.pop("mcpServers", None)  # The client can have removed the empty one.
            if project and record and not host and record.get("project_existed") is False:
                del doc["projects"][project]
                if not doc["projects"] and record.get("projects_existed") is False:
                    del doc["projects"]
            rendered = json_text(original, doc)
        if uninstall and record and not record["file_existed"] and not doc and settings.target == path:
            settings.check(raw if existed else None)
            path.unlink(missing_ok=True)
        else:
            settings.write(rendered.encode(), raw if existed else None)
        applied = read_servers(_config(path))
        if MCP_SERVER_NAME in applied if uninstall else not _entry_holds(applied.get(MCP_SERVER_NAME), entry):
            raise ValidationError(
                "Claude entry verification failed. Check the project and config directory before retrying."
            )
        if uninstall:
            record_path.unlink(missing_ok=True)
        if new_record is not None:
            if project and not new_record["file_existed"]:
                new_record["installed_sha256"] = hashlib.sha256(rendered.encode()).hexdigest()
            _atomic_write_text(record_path, json.dumps(new_record, indent=2) + "\n")
        return out

    def others(result):
        """The entries with other names in the same file, one for each further account."""
        if uninstall:
            return result
        from .client_entries import repair_claude_file
        from .install_mcp import launcher_command

        rows = repair_claude_file(
            path, str(command or launcher_command()), apply=not dry_run, managed=False, locked=True, settings=settings
        )
        if rows:
            result["other_entries"] = rows
            result["changed"] |= any(row["action"] in ("repair", "repaired") for row in rows)
        return result

    if dry_run:
        return others(update())
    make_directory(path.parent, parents=True, exist_ok=True)
    with FileLock(str(path) + ".bridge.lock", timeout=10), settings.writer():
        result = others(update())
        if target == "claude-code" and scope == "user" and not existing_only:
            from .fileio import atomic_write_text

            root = _skill_root(home, target, directory).resolve()
            key = hashlib.sha256(os.fsencode(os.path.normcase(str(root)))).hexdigest()
            record = home / ".dot_bridge" / "claude-profiles" / (key + ".json")
            if uninstall:
                record.unlink(missing_ok=True)
            else:
                atomic_write_text(record, json.dumps(str(root)))
        return result


def claude_code_dirs(code_dirs, *, all_profiles=False, environ=None):
    """Claude Code folders doctor inspects: the ones given, plus CLAUDE_CONFIG_DIR.

    `all_profiles` adds every ~/claude-profiles/*/.claude and the default ~/.claude.
    None stands for the default location (~/.claude.json and ~/.claude/skills).
    """
    env = bridge_env if environ is None else environ
    dirs = [Path(d).expanduser() for d in code_dirs or ()]
    current = (env.get("CLAUDE_CONFIG_DIR") or "").strip()
    if current:
        dirs.append(Path(current).expanduser())
    if all_profiles:
        dirs.extend(p for p in sorted((Path.home() / "claude-profiles").glob("*/.claude")) if p.is_dir())
        dirs.append(None)
    seen, out = set(), []
    for d in dirs:
        key = None if d is None else os.path.normcase(str(d.resolve()))
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _quote(path):
    return f'"{path}"'


def skill_repair(target, directory=None, home=None):
    """Exact command that installs or refreshes the checkout skill for one host."""
    if target == "codex":
        return f"dot_bridge --codex-home {_quote(home)} install-skill --target codex --force"
    command = "dot_bridge install-skill --target claude-code"
    folder = Path(directory).expanduser() if directory else Path.home() / ".claude"
    command += f" --claude-config-dir {_quote(folder.absolute())}"
    return command + " --force"


def inspect_hosts(home, code_dirs, desktop_dir, probe, *, all_claude_profiles=False, environ=None, profile_config=None):
    hosts = {}
    rows = [("claude-code", d) for d in claude_code_dirs(code_dirs, all_profiles=all_claude_profiles, environ=environ)]
    rows.append(("claude-desktop", desktop_dir))
    for target, directory in rows:
        key = f"{target}:{directory}" if directory and target == "claude-code" else target
        row = {"configured": False, "repair": f"dot_bridge install-mcp --target {target}"}
        hosts[key] = row
        if target == "claude-desktop":
            # dot_bridge has no file-based skill folder for the Chat tab to read or install.
            row.update(
                documents={"status": "unsupported"}, skill_supported=False, skill_installed=None, skill_current=None
            )
            if not directory:
                row["repair"] += " --claude-desktop-dir <folder from Edit Config>"
                row["probe_skipped"] = "Specify the Chat configuration folder with --claude-desktop-dir."
                continue
            row["repair"] += f" --claude-desktop-dir {_quote(directory)}"
            path = claude_path(target, directory)
        else:
            if directory is not None:
                row["repair"] += f" --claude-config-dir {_quote(directory)}"
                path = claude_path(target, directory)
                skills = Path(directory).expanduser() / "skills"
            else:
                path = Path.home() / ".claude.json"
                skills = Path.home() / ".claude" / "skills"
            from .documentation import inspect_docs

            row["documents"] = inspect_docs(skills.parent, "claude-code")
            row.update(skill_status(skills / "dot-bridge" / "SKILL.md"))
            row["skill_repair"] = skill_repair(target, directory)
        row["config_path"] = str(path)
        try:
            entry = _config(path).get("mcpServers", {}).get(MCP_SERVER_NAME)
            if entry is not None:
                row["configured"] = True
                if not isinstance(entry, dict):
                    raise ValidationError("Invalid bridge server entry.")
                status = inspect_server(entry, home, probe=probe, profile_config=profile_config)
                status.pop("repair")
                row.update(status)
        except ValidationError as exc:
            row.update(reachable=False, error=str(exc))
    return hosts


def skill_advisories(hosts):
    """One advisory per host whose skill is stale, or missing beside a configured server."""
    notes = []
    for name, row in hosts.items():
        if row.get("different_install") or row.get("skill_supported") is False or "skill_repair" not in row:
            continue
        where = row.get("skill_link_target") or row.get("skill_path")
        stale = row.get("skill_installed") and row.get("skill_current") is False
        missing = row.get("configured") and not row.get("skill_installed")
        for key, document in row.get("documents", {}).items():
            if key == "skills/dot-bridge/SKILL.md" and (stale or missing):
                continue
            if document["status"] in ("stale", "modified", "unverified") or (
                row.get("configured") and document["status"] == "missing"
            ):
                notes.append(
                    f"{name}: {key} {document['status']}. Review edits, then {row['skill_repair']} and reconnect."
                )
        if stale:
            via = f" (through link {row['skill_path']})" if row.get("skill_linked") else ""
            notes.append(f"{name}: skill at {where}{via} differs from the checkout. Repair: {row['skill_repair']}")
        elif missing:
            notes.append(f"{name}: bridge configured but its skill is missing. Repair: {row['skill_repair']}")
    return notes


def host_skill_advisories(home, running, environ=None, *, skip=()):
    """One line per installed host copy of the dot-bridge skill whose tool-spec stamp differs from the running
    server's (`running`), each naming its refresh command. Checks this profile's CODEX_HOME, ~/.agents and the
    Claude Code folder (CLAUDE_CONFIG_DIR, else ~/.claude). A copy that is not installed is not reported."""
    from .agent_spec import skill_stamp

    env = bridge_env if environ is None else environ
    claude = (env.get("CLAUDE_CONFIG_DIR") or "").strip() or None
    copies = (
        (Path(home), skill_repair("codex", home=home)),
        (Path.home() / ".agents", "dot_bridge install-skill --target agents --force"),
        (Path(claude).expanduser() if claude else Path.home() / ".claude", skill_repair("claude-code", claude)),
    )
    notes, seen = [], set()
    for root, command in copies:
        if root.resolve() in skip:
            continue
        path = root / "skills" / "dot-bridge" / "SKILL.md"
        try:
            key = os.path.normcase(str(path.resolve()))
            if key in seen or not path.is_file():
                continue
        except OSError:
            continue
        seen.add(key)
        try:
            stamp = skill_stamp([path])
        except (OSError, UnicodeError):
            notes.append(f"Skill {path} remains unverified. Check that the file uses UTF-8. Run {command}.")
            continue
        if stamp != running:
            notes.append(f"Skill {path} has tool spec {stamp or 'unknown'}; this server runs {running}. Run: {command}")
    return notes


def _is_link(path):
    """A symlink or a Windows junction (Path.is_junction needs Python 3.12)."""
    try:
        if path.is_symlink():
            return True
        tag = getattr(os.lstat(path), "st_reparse_tag", 0)
    except OSError:
        return False
    return tag == 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT; cloud placeholders carry other tags


def skill_status(path):
    """Content check against the checkout, following links and naming their target."""
    path = Path(path)
    links = [p for p in (path, path.parent, path.parent.parent) if _is_link(p)]
    exists = path.is_file()
    try:
        current = (
            exists and SKILL.is_file() and path.read_text(encoding="utf-8-sig") == SKILL.read_text(encoding="utf-8-sig")
        )
    except (OSError, UnicodeError):
        current = None
    out = {
        "skill_path": str(path),
        "skill_installed": exists,
        "skill_current": current,
        "skill_linked": bool(links),
    }
    if links:
        out["skill_link"] = str(links[0])
        try:
            out["skill_link_target"] = str(path.resolve())
        except OSError:
            out["skill_link_target"] = None
    return out


def _skill_root(home, target, directory):
    if target == "agents":
        return Path.home() / ".agents"
    if target == "codex":
        return Path(home)
    return Path(directory or bridge_env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def install_skill(home, target, directory, dry_run, *, uninstall=False, detach_link=False, force=False):
    from .documentation import refresh
    from .registry import registered_path

    root = _skill_root(home, target, directory)
    dest = registered_path(root, "H/skills/{name}/SKILL.md", name="dot-bridge")
    rows = refresh(root, target, preview=dry_run, remove=uninstall, detach=detach_link, force=force, strict=True)
    primary = rows["skills/dot-bridge/SKILL.md"]
    info = skill_status(dest)
    label = "Planned skill action" if dry_run else "Completed skill action"
    notices = [
        f"{key} left unchanged ({row['problem']}). {label} is {primary['action']}."
        for key, row in rows.items()
        if row.get("problem") and "/" not in key
    ]
    return dict(
        **({"notices": notices} if notices else {}),
        target=target,
        path=str(dest),
        action=primary["action"],
        changed=any(r["action"] != "none" for r in rows.values()),
        dry_run=dry_run,
        backup=primary["action"] not in ("install", "none"),
        backup_path=primary["backup_path"],
        linked=info["skill_linked"],
        documents=rows,
        **info,
    )


def claude_env(origin: str, *, api_key: str | None, model: str) -> dict[str, str]:
    """Private overrides for a clean Claude child environment. Never log or persist this mapping."""
    from urllib.parse import urlsplit

    try:
        url = urlsplit(origin)
        port = url.port
    except ValueError:
        raise ValidationError("Invalid Claude gateway origin.") from None
    if (
        not re.fullmatch(r"https?://(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\])(?::[0-9]+)?/?", origin)
        or not url.hostname
        or port == 0
        or (url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"))
    ):
        raise ValidationError("Use a gateway origin without /v1. Plain HTTP requires loopback.")
    if (
        (api_key is not None and (not isinstance(api_key, str) or not re.fullmatch(r"[!-~]+", api_key)))
        or not isinstance(model, str)
        or not re.fullmatch(r"[a-zA-Z0-9_.+/~@-]{1,160}", model)
    ):
        raise ValidationError("Supply a gateway key and an explicit model or profile alias.")
    return {
        "ANTHROPIC_BASE_URL": origin.rstrip("/"),
        **({"ANTHROPIC_API_KEY": api_key} if api_key is not None else {}),
        "ANTHROPIC_MODEL": model,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
    }


def checked_model(home, model, effort, *, explicit=True, gateway_port=None):
    """Validate against the selected account before changing any client state."""
    from .catalog import base_rows, cached_models, local_catalog_path, read_local_catalog, resolve_alias
    from .dots_workers import validate_dots
    from .model_aliases import profile_aliases

    rows = base_rows(cached_models(home)) or base_rows(read_local_catalog(local_catalog_path(home)) or [])
    if not rows and gateway_port:
        from .machines import gateway_catalog

        rows = base_rows(gateway_catalog(home, gateway_port) or [])
        if not rows:
            raise ValidationError("The machine gateway returned no model list. Check dot_bridge gateway status.")
    if not rows:
        raise ValidationError(
            "No model catalog for this profile. Run dot_bridge use dots to populate the managed catalog."
        )
    try:
        base, level, _ = resolve_alias(model, effort, rows, configured=profile_aliases(home))
        target, actual, _, _ = validate_dots({"model": base, "effort": level}, home, lambda: rows)
    except ValidationError as exc:
        raise ValidationError(
            f"{exc} Run dot_bridge models and choose an offered model and effort.", code=exc.code
        ) from exc
    if explicit and effort and actual != effort.lower():
        raise ValidationError(f"The model pins {actual} effort. Retry with {actual} effort.")
    return target, actual
