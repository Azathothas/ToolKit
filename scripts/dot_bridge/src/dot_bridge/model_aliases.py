# SPDX-License-Identifier: 0BSD
"""Profile-owned, one-hop model aliases shared by gateway and worker admission."""

import json
import logging
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import ValidationError
from .registry import registered_path

_NAME = re.compile(r"[a-zA-Z0-9_.+/~-]{1,160}")


@dataclass(frozen=True)
class ModelAlias:
    model: str
    effort: str | None = None
    context_window: int | None = None

    def apply(self, requested, effort, window):
        return self.model, self.effort or effort, self.context_window or window, f"{requested}->{self.model}"


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate key")
    return data


def load_aliases(home: Path | None) -> dict[str, ModelAlias]:
    if home is None:
        return {}
    path = registered_path(home, "D/model-aliases.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValidationError("Cannot read model-aliases.json. Check JSON syntax and duplicate keys.") from exc
    if not isinstance(data, dict):
        raise ValidationError("model-aliases.json must map names to models.")
    aliases = {}
    for name, target in data.items():
        if isinstance(target, str):
            target = {"model": target}
        if not isinstance(target, dict) or target.keys() - {"model", "effort", "context_window"}:
            raise ValidationError("Expected model, optional effort and context_window in model-aliases.json.")
        model, effort, window = target.get("model"), target.get("effort"), target.get("context_window")
        if not _NAME.fullmatch(name.removesuffix("*")) or not isinstance(model, str) or not _NAME.fullmatch(model):
            raise ValidationError("Invalid alias or target in model-aliases.json. Only a trailing * is supported.")
        if effort is not None and (not isinstance(effort, str) or not re.fullmatch("[a-z0-9_-]+", effort)):
            raise ValidationError(f"Invalid effort for alias {name}.")
        if window is not None and (type(window) is not int or window <= 0):
            raise ValidationError(f"Invalid context_window for alias {name}.")
        aliases[name] = ModelAlias(model, effort, window)
    return aliases


_warned: dict[Path, tuple[int, int] | None] = {}
_warning_lock = threading.Lock()


def profile_aliases(home: Path | None) -> dict[str, ModelAlias]:
    """Invalid optional configuration must never make the real catalog unavailable."""
    try:
        return load_aliases(home)
    except ValidationError:
        path = registered_path(home, "D/model-aliases.json")
        try:
            stat = path.stat()
            revision = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            revision = None
        with _warning_lock:
            if path in _warned and _warned[path] == revision:
                return {}
            _warned[path] = revision
        logging.getLogger(__name__).warning(
            "Invalid model-aliases.json. Check the profile's alias names and JSON syntax. Using base models."
        )
        return {}


def resolve_model(aliases, requested, effort, window):
    """An exact alias wins, then the longest matching prefix. No recursion or implicit default."""
    if aliases and isinstance(requested, str) and _NAME.fullmatch(requested):
        alias = aliases.get(requested)
        if alias is None:
            matching = (key for key in aliases if key.endswith("*") and requested.startswith(key[:-1]))
            alias = aliases.get(max(matching, key=len, default=""))
        if alias:
            return alias.apply(requested, effort, window)
    return requested, effort, window, None


def choices(slugs, aliases) -> str:
    models = ", ".join(sorted(set(slugs))) or "(catalog unavailable)"
    return f"Models in this profile's catalog: {models}. Configured aliases: {', '.join(sorted(aliases)) or '(none)'}."


def alias_eligible(target: dict[str, Any] | None, effort=None, window=None) -> bool:
    """Check a pin against the upstream row before exposing or admitting an alias."""
    from .agent_spec import CONTEXT_WINDOW_FALLBACK, DOTS_CONTEXT_WINDOW_MIN
    from .asb import known_efforts
    from .catalog import supported_efforts

    if not target or target.get("dot_bridge_alias") or target.get("hidden") or target.get("visibility") == "hide":
        return False
    levels = supported_efforts(target) or target.get("supported_efforts") or known_efforts()
    maximum = target.get("max_context_window") or CONTEXT_WINDOW_FALLBACK
    return (not effort or effort in levels) and (
        window is None or isinstance(maximum, int) and DOTS_CONTEXT_WINDOW_MIN <= window <= maximum
    )


def project_aliases(home: Path | None, rows: list[dict[str, Any]], *, key="slug", normalized=None):
    """Keep upstream rows intact. Patterns are discovery metadata, never picker choices."""
    aliases = profile_aliases(home)
    offered = rows if normalized is None else normalized
    if not aliases:
        return offered, {}
    real = {row[key]: row for row in rows if not row.get("dot_bridge_alias")}
    available = {row[key]: row for row in offered if not row.get("dot_bridge_alias")}
    projected = {}
    patterns = {}
    for name, alias in aliases.items():
        target = real.get(alias.model)
        if not alias_eligible(target, alias.effort, alias.context_window) or alias.model not in available:
            continue
        entry = dict(
            available[alias.model], dot_bridge_alias=True, alias_of=alias.model, display_name=f"{name} ({alias.model})"
        )
        entry[key] = name
        window = alias.context_window
        if window is None and normalized is None:
            window = target.get("max_context_window")
        if window:
            entry["context_window"] = window
            if key == "id" and target.get("effective_context_window") and target.get("context_window"):
                entry["effective_context_window"] = int(
                    window * target["effective_context_window"] / target["context_window"]
                )
        if alias.effort:
            entry["default_reasoning_level" if key == "slug" else "default_effort"] = alias.effort
            if key == "slug":
                levels = target.get("supported_reasoning_levels") or []
                entry["supported_reasoning_levels"] = [
                    e for e in levels if (e.get("effort") if isinstance(e, dict) else e) == alias.effort
                ] or [{"effort": alias.effort}]
            else:
                entry["supported_efforts"] = [alias.effort]
        if name.endswith("*"):
            patterns[name] = {
                "model": alias.model,
                "effort": alias.effort,
                "context_window": entry.get("context_window"),
            }
        else:
            # Preserve shadowed metadata through a serialized gateway -> desktop picker
            # round trip. A later projection may change options or remove this pin.
            if key == "slug" and name in real:
                entry["dot_bridge_original"] = dict(real[name])
            projected[name] = entry
    return [r for r in offered if r[key] not in projected] + list(projected.values()), patterns
