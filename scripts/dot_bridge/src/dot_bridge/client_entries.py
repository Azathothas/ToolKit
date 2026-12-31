# SPDX-License-Identifier: 0BSD
"""Saved client entries of any name that start this command.

A user with several accounts has one entry for each: other names, other --codex-home. Each of them must start after
an update. Only what this release refuses is changed. The name, the home and all other arguments stay.
"""

import json
import os
import re
import shutil
import tomllib
from contextlib import nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path

from .fileio import SettingsFile, read_shared_bytes
from .errors import ValidationError

PYTHON_FORM = ["-P", "-m", "dot_bridge"]
CREDENTIALS = re.compile(r"""(?im)(?:token|api[_-]?key|password|authorization)["']?\s*=""")


def _same(left, right):
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def _owner(command, args, launcher):
    """ours, other (another existing installation), missing (its program is gone) or None for another program."""
    from .install_mcp import BARE_LAUNCHERS, launcher_directory

    if not isinstance(command, str) or not command:
        return None
    if args[:3] == PYTHON_FORM:
        if not re.fullmatch(r"python(?:3(?:[.]\d+)?)?(?:[.]exe)?", Path(command).name, re.I):
            return None
        import sys

        if _same(command, sys.executable):
            return "ours"
        return "missing" if Path(command).is_absolute() and not Path(command).is_file() else "other"
    if command in BARE_LAUNCHERS:
        found = shutil.which(command)
        return "ours" if found is None or Path(found).resolve() == Path(launcher).resolve() else "other"
    if not launcher_directory(command):
        return None
    if _same(command, launcher) or Path(command).resolve() == Path(launcher).resolve():
        return "ours"
    return "other" if Path(command).is_file() else "missing"


def _refusal(words):
    """(understood, why the server would not start with these arguments). Nothing is run."""
    from .cli import _build_parser

    try:
        with redirect_stdout(StringIO()):
            options = _build_parser(json_errors=True).parse_args(words)
    except ValidationError as exc:
        return False, str(exc).removesuffix(" No work was admitted.")
    except SystemExit:
        return False, "These arguments do not start a server."
    if options.command != "mcp":
        return False, f"The entry runs the command {options.command}, not mcp."
    home = options.codex_home
    if home and options.profiles is None and not Path(home).expanduser().is_dir():
        return True, f"The profile directory {home} does not exist."
    return True, None


def examine(entry, launcher):
    """(row, new entry or None) for an entry that starts this command, else None."""
    from .install_mcp import OLD_TOOL_SET, _configured_option, desktop_command, public_command, without_old_tool_set

    if not isinstance(entry, dict) or "url" in entry:
        return None
    command, args = public_command(entry)
    args = [] if "args" not in entry else args
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        args = None
    owner = _owner(command, args or [], launcher)
    if owner is None:
        return None
    if args is None:
        return dict(action="none", codex_home=None, problem="Its arguments are not a list of text."), None
    prefix = args[:3] if args[:3] == PYTHON_FORM else []
    words = args[len(prefix) :]
    row = dict(action="none", codex_home=_configured_option(words, "--codex-home"), problem=None)
    if owner == "other":
        return dict(row, skipped="other_installation", launcher=entry["command"]), None
    if owner == "missing":
        return dict(row, problem=f"Its program {entry['command']} does not exist."), None
    try:
        fixed = without_old_tool_set(words)
    except ValidationError as exc:
        return dict(row, problem=str(exc)), None
    understood, row["problem"] = _refusal(fixed)
    if understood and not row["problem"]:
        public, argv = desktop_command(launcher, fixed)
        if public != launcher and (entry["command"] != public or entry["args"] != argv):
            row.update(action="repair", change="Start this MCP server without a console window.")
            return row, {**entry, "command": public, "args": argv}
    if fixed == words or not understood:
        return row, None  # Arguments that this release does not understand stay as the user wrote them.
    row.update(action="repair", change=f"It has the old name {OLD_TOOL_SET}.")
    return row, {**entry, "args": [*entry["args"][: len(entry["args"]) - len(words)], *fixed]}


def _groups(doc):
    """Every server table of a Claude file: the user's and that of each project."""
    yield "", doc.get("mcpServers")
    projects = doc.get("projects")
    for folder, project in projects.items() if isinstance(projects, dict) else ():
        if isinstance(project, dict):
            yield folder, project.get("mcpServers")


def _plan(groups, launcher, managed):
    from .install_mcp import MCP_SERVER_NAME

    rows, changes = [], []
    for scope, servers in groups:
        for name, entry in servers.items() if isinstance(servers, dict) else ():
            if name == MCP_SERVER_NAME and not scope and not managed:
                continue  # Its installer reports and repairs it.
            found = examine(entry, launcher)
            if found is None:
                continue
            row, new = found
            rows.append(dict(name=name, **({"project": scope} if scope else {}), **row))
            if new is not None:
                changes.append((servers, name, new))
    return rows, changes


def _done(rows, apply):
    for row in rows:
        if row["action"] == "repair" and apply:
            row["action"] = "repaired"
    return rows


def repair_claude_file(path, launcher, *, apply, managed=True, locked=False, settings=None):
    """The rows of one Claude file. `managed` includes the entry that install-mcp writes."""
    from .profile_locks import FileLock

    from .hosts import _config
    from .settings_text import json_text
    from .install_mcp import _backup_file

    settings = settings if settings is not None else SettingsFile(path)
    if not settings.target.is_file():
        return []
    rows, changes = _plan(_groups(_config(path)), launcher, managed)
    if not apply or not changes:
        return rows
    client = nullcontext() if locked else FileLock(str(path) + ".bridge.lock", timeout=10)
    with client, nullcontext() if locked else settings.writer():
        raw = read_shared_bytes(path)
        doc = _config(path, raw)
        rows, changes = _plan(_groups(doc), launcher, managed)
        if not changes:
            return rows
        for servers, name, new in changes:
            servers[name] = new

        settings.check(raw)
        _backup_file(path)
        settings.write(json_text(raw, doc).encode(), raw)
        if _config(path) != doc:
            raise ValidationError(f"The repair of {path} could not be verified. Its backup is beside it.")
        return _done(rows, apply)


def repair_codex_file(home, launcher, *, apply, managed=True):
    """The rows of one config.toml. The rest of the file keeps its text."""
    from .settings_text import parse_toml
    from .install_mcp import (
        _read_config_text,
        _splice_toml_section,
        _tracked_backup,
        _verified_splice,
        _warn_rewrite,
        _write_config_text,
        config_lock,
    )

    home = Path(home).expanduser().resolve()
    path = home / "config.toml"
    settings = SettingsFile(path)
    if not path.is_file():
        return []

    def read():
        try:
            text, bom = _read_config_text(path)
            data = parse_toml(text)
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ValidationError(f"Could not parse {path}: {exc}") from exc
        return text, bom, data, *_plan([("", data.get("mcp_servers"))], launcher, managed)

    text, bom, data, rows, changes = read()
    if not changes:
        return rows
    if CREDENTIALS.search(text):
        reason = "can hold inline credentials, and a backup would copy them"
        for row in rows:
            if row["action"] == "repair":
                hand = f"{path} {reason}. Remove --tool-set by hand."
                row.update(action="none", problem=f"{row.pop('change')} {hand}", starts=row["problem"] is None)
        return rows
    if not apply:
        return rows
    with config_lock(home):
        text, bom, data, rows, changes = read()
        candidate = text
        rewritten = []
        for servers, name, new in changes:
            candidate = _splice_toml_section(candidate, entry=new, name=name, rewritten=rewritten)
            servers[name] = new
        if changes:
            candidate = _verified_splice(candidate, data, text, rewritten)
            backup = _tracked_backup(home, path)
            _warn_rewrite(rewritten, backup)
            _write_config_text(settings, candidate, bom=bom, original=text)
        return _done(rows, apply)


def claude_files(homes):
    """The Claude Code files that this computer is known to use, with the custom folders that install-mcp recorded."""
    from .hosts import claude_code_dirs, claude_path

    recorded = []
    for record in (r for home in homes for r in (Path(home) / ".dot_bridge/claude-profiles").glob("*.json")):
        try:
            folder = json.loads(read_shared_bytes(record))
        except (OSError, ValueError):
            continue  # The update names a broken record.
        if isinstance(folder, str) and Path(folder).is_absolute():
            recorded.append(folder)
    default = Path.home() / ".claude"
    folders = claude_code_dirs(recorded, all_profiles=True)
    return list(dict.fromkeys(claude_path("claude-code", d or default) for d in folders))


def repair_known(homes, launcher, *, apply, skip=()):
    """Every known client file that has such an entry: {path: rows}. One unreadable file stops no other."""
    skip = {Path(p).resolve() for p in skip}
    work = [(path, lambda path=path: repair_claude_file(path, launcher, apply=apply)) for path in claude_files(homes)]
    work += [
        (Path(home) / "config.toml", lambda home=home: repair_codex_file(home, launcher, apply=apply)) for home in homes
    ]
    out = {}
    for path, repair in work:
        if path.resolve() in skip:
            continue
        try:
            rows = repair()
        except (ValidationError, OSError, RuntimeError, ValueError) as exc:
            rows = [dict(name=None, action="none", codex_home=None, problem=str(exc))]
        if rows:
            out[str(path)] = rows
    return out


def still_connected(home, launcher):
    """What starts this program also after the detach of this home: one line each, with the way to end it."""
    from .install_mcp import DEFAULT_MODEL_PROVIDER_ID, MCP_SERVER_NAME
    from .post_install import _shell_path

    bridge, config = f"dot_bridge --codex-home {_shell_path(home)}", Path(home) / "config.toml"
    lines = []
    try:
        providers = tomllib.loads(read_shared_bytes(config).decode("utf-8-sig")).get("model_providers")
    except (OSError, ValueError):
        providers = None
    if isinstance(providers, dict) and DEFAULT_MODEL_PROVIDER_ID in providers:
        lines.append(f"The model provider in {config} starts it. Run `{bridge} install-provider --uninstall`.")
    for path, rows in repair_known([home], launcher, apply=False).items():
        for row in rows:
            own = row["name"] == MCP_SERVER_NAME and not row.get("project")
            if row["name"] is None or row.get("skipped") or (own and _same(path, config)):
                continue  # The detach itself removes the entry of this home.
            own = own and bool(row["codex_home"])  # The installer refuses an entry that names no home.
            if row["codex_home"] and not _same(row["codex_home"], home):
                continue
            end = f"Run `{bridge} install-mcp --target claude-code --uninstall`." if own else "Remove that entry."
            lines.append(f"The client entry {row['name']} in {path} starts it. {end}")
    return lines


def advice(files):
    """One line for each entry that would not start now, and for each that starts with an old name."""
    lines = []
    for path, rows in files.items():
        for row in rows:
            if row["name"] is None:
                lines.append(f"Could not inspect the client file {path}. {row['problem']}")
                continue
            what = f"The client entry {row['name']} in {path}"
            if row["action"] == "repair":
                starts = "" if row["problem"] else " It still starts."
                lines.append(f"{what}: {row['change']}{starts} Run dot_bridge update to repair it.")
            if row.get("starts"):
                lines.append(f"{what} still starts. {row['problem']}")
            elif row["problem"]:
                lines.append(f"{what} does not start. {row['problem']} Correct or remove it.")
    return lines
