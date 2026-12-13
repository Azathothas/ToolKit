# SPDX-License-Identifier: 0BSD
"""Atomic MCP config installer (`install-mcp`) and ~/bin launcher installer (`install`).

Wires `[mcp_servers.dot_bridge]` into Codex config.toml files while preserving
existing comments and formatting, honoring CODEX_HOME precedence, making a
timestamped backup, and writing atomically with Windows os.replace retry.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import datetime as dt
import os
import re
import shlex
import shutil
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any

import tomli_w

from .errors import ValidationError
from .profiles import discover_profiles, resolve_profile

MCP_SERVER_NAME = "dot_bridge"
DEFAULT_TOOL_TIMEOUT_SEC = 300
DEFAULT_STARTUP_TIMEOUT_SEC = 30

_TABLE_HEADER_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
_CMD_UNSAFE_RE = re.compile(r'["%\r\n\x00-\x1f]')


def project_root() -> Path:
    """Return the scripts/dot_bridge checkout root."""
    return Path(__file__).resolve().parents[2]


def launcher_command(*, root: Path | None = None, platform_name: str | None = None) -> str:
    """Return the platform-appropriate launcher path for config.toml."""
    base = (root or project_root()).resolve()
    plat = platform_name or os.name
    if plat == "nt":
        return str(base / "dot_bridge.cmd")
    return str(base / "dot_bridge")


def build_mcp_server_entry(
    codex_home: Path,
    *,
    command: str | None = None,
    allow_cross_profile: bool = False,
    allow_direct_refresh: bool = False,
    tool_timeout_sec: int = DEFAULT_TOOL_TIMEOUT_SEC,
    startup_timeout_sec: int = DEFAULT_STARTUP_TIMEOUT_SEC,
) -> dict[str, Any]:
    cmd = command or launcher_command()
    args = ["--codex-home", str(codex_home.resolve())]
    if allow_cross_profile:
        args.append("--allow-cross-profile")
    if allow_direct_refresh:
        args.append("--allow-direct-refresh")
    args.append("mcp")
    return {
        "command": cmd,
        "args": args,
        "env_vars": ["CODEX_HOME"],
        "tool_timeout_sec": int(tool_timeout_sec),
        "startup_timeout_sec": int(startup_timeout_sec),
    }


def _replace_with_retry(src: Path, dst: Path) -> None:
    last_err: OSError | None = None
    for attempt in range(1, 12):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            last_err = exc
            time.sleep(0.05 * attempt)
    if last_err is not None:
        raise last_err


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def _backup_file(path: Path) -> Path | None:
    if not path.is_file():
        return None
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(f"{path.name}.dot_bridge-backup-{stamp}")
    counter = 1
    while backup.exists():
        backup = path.with_name(f"{path.name}.dot_bridge-backup-{stamp}-{counter}")
        counter += 1
    shutil.copy2(path, backup)
    return backup


def _header_matches_dot_bridge(header_inner: str) -> bool:
    normalized = ".".join(part.strip().strip('"').strip("'") for part in header_inner.split("."))
    return normalized == f"mcp_servers.{MCP_SERVER_NAME}" or normalized.startswith(f"mcp_servers.{MCP_SERVER_NAME}.")


def _render_dot_bridge_section(entry: dict[str, Any]) -> str:
    return tomli_w.dumps({"mcp_servers": {MCP_SERVER_NAME: entry}}).strip() + "\n"


def _splice_toml_section(original_text: str, *, entry: dict[str, Any] | None) -> str:
    """Insert, replace, or remove [mcp_servers.dot_bridge] while preserving comments & formatting."""
    lines = original_text.splitlines(keepends=True)
    new_lines: list[str] = []
    skip = False
    replaced = False
    section_block = _render_dot_bridge_section(entry) if entry is not None else ""

    for line in lines:
        m = _TABLE_HEADER_RE.match(line)
        if m:
            if _header_matches_dot_bridge(m.group(1)):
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
            new_lines[-1] = new_lines[-1] + "\n"
        if new_lines and new_lines[-1].strip() != "":
            new_lines.append("\n")
        new_lines.append(section_block)

    return "".join(new_lines)


def update_codex_config(
    codex_home: Path,
    *,
    command: str | None = None,
    allow_cross_profile: bool = False,
    allow_direct_refresh: bool = False,
    tool_timeout_sec: int = DEFAULT_TOOL_TIMEOUT_SEC,
    startup_timeout_sec: int = DEFAULT_STARTUP_TIMEOUT_SEC,
    uninstall: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Safely update `$CODEX_HOME/config.toml` preserving comments with backup + atomic replace."""
    resolved_home = codex_home.expanduser().resolve()
    config_path = resolved_home / "config.toml"
    existed = config_path.is_file()
    original_text = ""
    data: dict[str, Any] = {}
    if existed:
        try:
            original_text = config_path.read_text(encoding="utf-8-sig")
            data = tomllib.loads(original_text)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ValidationError(f"Could not parse {config_path}: {exc}") from exc

    servers = data.get("mcp_servers")
    if servers is not None and not isinstance(servers, dict):
        raise ValidationError(f"Expected [mcp_servers] table in {config_path}, found {type(servers).__name__}.")
    servers_dict = servers if isinstance(servers, dict) else {}

    if uninstall:
        existed_entry = MCP_SERVER_NAME in servers_dict
        changed = existed_entry
        desired: dict[str, Any] | None = None
    else:
        desired = build_mcp_server_entry(
            resolved_home,
            command=command,
            allow_cross_profile=allow_cross_profile,
            allow_direct_refresh=allow_direct_refresh,
            tool_timeout_sec=tool_timeout_sec,
            startup_timeout_sec=startup_timeout_sec,
        )
        changed = servers_dict.get(MCP_SERVER_NAME) != desired

    rendered = original_text
    if changed:
        # First try comment-preserving section splice; verify round-trip parses to exact expected state.
        candidate = _splice_toml_section(original_text, entry=desired)
        try:
            parsed_candidate = tomllib.loads(candidate)
            cand_servers = parsed_candidate.get("mcp_servers")
            cand_entry = cand_servers.get(MCP_SERVER_NAME) if isinstance(cand_servers, dict) else None
            if (uninstall and cand_entry is None) or (not uninstall and cand_entry == desired):
                rendered = candidate
            else:
                raise ValueError("Spliced TOML did not match desired entry")
        except (ValueError, tomllib.TOMLDecodeError):
            # Fallback for inline-table `[mcp_servers]` definitions: serialize whole document.
            updated_doc = dict(data)
            updated_servers = dict(servers_dict)
            if uninstall:
                updated_servers.pop(MCP_SERVER_NAME, None)
            else:
                assert desired is not None
                updated_servers[MCP_SERVER_NAME] = desired
            updated_doc["mcp_servers"] = updated_servers
            rendered = tomli_w.dumps(updated_doc)
            tomllib.loads(rendered)

    backup_path: Path | None = None
    if changed and not dry_run:
        backup_path = _backup_file(config_path)
        _atomic_write_text(config_path, rendered)

    return {
        "codex_home": str(resolved_home),
        "config_path": str(config_path),
        "changed": changed,
        "dry_run": dry_run,
        "action": "uninstall" if uninstall else "install",
        "backup_path": str(backup_path) if backup_path else None,
        "entry": None if uninstall else desired,
    }


def install_mcp_for_targets(
    *,
    codex_home: Path | None = None,
    profile_name: str | None = None,
    all_profiles: bool = False,
    config_path: Path | None = None,
    command: str | None = None,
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

    results: list[dict[str, Any]] = []
    for name, home in targets:
        res = update_codex_config(
            home,
            command=command,
            allow_cross_profile=allow_cross_profile,
            allow_direct_refresh=allow_direct_refresh,
            uninstall=uninstall,
            dry_run=dry_run,
        )
        res["profile"] = name
        results.append(res)
    return results


def install_launchers(
    *,
    dest_dir: str | Path | None = None,
    root: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Install dot_bridge shims into ~/bin (or dest_dir) without modifying PATH."""
    src_root = (root or project_root()).resolve()
    target_dir = Path(dest_dir).expanduser().resolve() if dest_dir else (Path.home() / "bin").resolve()

    sh_src = src_root / "dot_bridge"
    cmd_src = src_root / "dot_bridge.cmd"
    ps1_src = src_root / "dot_bridge.ps1"

    cmd_str = str(cmd_src)
    if _CMD_UNSAFE_RE.search(cmd_str):
        raise ValidationError(
            f"Checkout path contains characters unsafe for cmd.exe shims (quotes, %, or control chars): {cmd_str}"
        )

    sh_shim = f'#!/bin/sh\nexec {shlex.quote(str(sh_src))} "$@"\n'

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
    if not dry_run:
        target_dir.mkdir(parents=True, exist_ok=True)

    sh_dst = target_dir / "dot_bridge"
    if not dry_run:
        _atomic_write_text(sh_dst, sh_shim)
        if os.name != "nt":
            try:
                os.chmod(sh_dst, 0o755)
            except OSError:
                pass
    installed.append(str(sh_dst))

    cmd_dst = target_dir / "dot_bridge.cmd"
    if not dry_run:
        _atomic_write_bytes(cmd_dst, cmd_bytes)
    installed.append(str(cmd_dst))

    ps1_dst = target_dir / "dot_bridge.ps1"
    if not dry_run:
        _atomic_write_bytes(ps1_dst, ps1_bytes)
    installed.append(str(ps1_dst))

    # Plane 3 Local Work executor shims (`dot_executor*` -> `dot_bridge exec wrap -- <args>`).
    ex_sh_shim = f'#!/bin/sh\nexec {shlex.quote(str(sh_src))} exec wrap -- "$@"\n'
    if cmd_str.isascii():
        ex_cmd_bytes = f'@"{cmd_str}" exec wrap -- %*\r\n'.encode("ascii")
    else:
        ex_cmd_bytes = f'@echo off\r\nchcp 65001 >nul\r\n@"{cmd_str}" exec wrap -- %*\r\n'.encode()
    ex_ps1_text = f"& '{ps1_escaped}' exec wrap -- @args\r\nexit $LASTEXITCODE\r\n"
    ex_ps1_bytes = ex_ps1_text.encode("ascii") if ex_ps1_text.isascii() else ex_ps1_text.encode("utf-8-sig")

    ex_sh_dst = target_dir / "dot_executor"
    if not dry_run:
        _atomic_write_text(ex_sh_dst, ex_sh_shim)
        if os.name != "nt":
            try:
                os.chmod(ex_sh_dst, 0o755)
            except OSError:
                pass
    installed.append(str(ex_sh_dst))

    ex_cmd_dst = target_dir / "dot_executor.cmd"
    if not dry_run:
        _atomic_write_bytes(ex_cmd_dst, ex_cmd_bytes)
    installed.append(str(ex_cmd_dst))

    ex_ps1_dst = target_dir / "dot_executor.ps1"
    if not dry_run:
        _atomic_write_bytes(ex_ps1_dst, ex_ps1_bytes)
    installed.append(str(ex_ps1_dst))

    return {
        "dest_dir": str(target_dir),
        "source_root": str(src_root),
        "installed": installed,
        "path_modified": False,
        "dry_run": dry_run,
    }
