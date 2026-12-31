# SPDX-License-Identifier: 0BSD
"""Locate a profile before loading its configuration or the MCP runtime."""

import os
from pathlib import Path

from .registry import process as bridge_env


def _expand_path(raw: str) -> Path:
    expanded = os.path.expandvars(os.path.expanduser(raw.strip()))
    return Path(expanded).resolve()


def default_codex_home() -> Path:
    return (Path.home() / ".codex").resolve()


def cg_profiles_config_path(override: str | Path | None = None) -> Path:
    if override is not None:
        return _expand_path(str(override))
    env_path = bridge_env.get("CG_PROFILES_CONFIG")
    if env_path and env_path.strip():
        return _expand_path(env_path)
    from .registry import registered_path

    return registered_path(Path.home(), "~/.cg_profiles.json").resolve()
