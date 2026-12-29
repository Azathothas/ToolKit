# SPDX-License-Identifier: 0BSD
"""Profile-owned, one-hop model aliases shared by gateway and worker admission."""

import json
import logging
import os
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
    return _load_aliases(home, warn=False)[0]


def _load_aliases(home, *, warn):
    if home is None:
        return {}, True
    path = registered_path(home, "D/model-aliases.json")
    revision = None
    try:
        with path.open(encoding="utf-8-sig") as stream:
            stat = os.fstat(stream.fileno())
            revision = (stat.st_mtime_ns, stat.st_size)
            data = json.load(stream, object_pairs_hook=_unique)
        builtin = True
        if isinstance(data, dict) and isinstance(data.get("builtin"), bool):
            builtin = data.pop("builtin")
        return _parse_aliases(data), builtin
    except FileNotFoundError:
        return {}, True
    except (OSError, ValueError) as exc:
        if not warn:
            raise ValidationError("Cannot read model-aliases.json. Check JSON syntax and duplicate keys.") from exc
    except ValidationError:
        if not warn:
            raise
    with _warning_lock:
        if path not in _warned or _warned[path] != revision:
            logging.getLogger(__name__).warning(
                "Invalid model-aliases.json. Check the profile's alias names and JSON syntax. Using base models."
            )
            _warned[path] = revision
    return {}, False


def _parse_aliases(data):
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
    return profile_alias_config(home)[0]


def profile_alias_config(home):
    return _load_aliases(home, warn=True)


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


def choices(slugs, aliases, home=None) -> str:
    """The models to choose from. With a home, without those that the service refuses for Dot workers now."""
    from .model_health import refused_models

    offered = set(slugs).difference(refused_models(home) if home else ())
    models = ", ".join(sorted(offered or set(slugs))) or "(catalog unavailable)"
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


def _family_targets(rows, key):
    from .agent_spec import DOTS_CONTEXT_WINDOW_MIN

    return {
        row[key]: row
        for row in rows
        if row.get(key)
        and not row[key].startswith("dot:")
        and "@" not in row[key]
        and alias_eligible(row, window=DOTS_CONTEXT_WINDOW_MIN)
    }


def recommended_aliases(rows, key="slug", default=None):
    from .agent_spec import DEFAULT_MODEL

    offered = _family_targets(rows, key)
    candidates = sorted(offered, key=lambda name: (not alias_eligible(offered[name], "high"), name))
    main = next((name for name in (default, DEFAULT_MODEL, *candidates) if name in offered), None)
    if not main:
        return {}
    result = {"claude-sonnet*": ModelAlias(main)}
    if alias_eligible(offered[main], "high"):
        result["claude-opus*"] = ModelAlias(main, "high")
    fast = next(
        (
            name
            for name in ("gpt-6.2-sol", *sorted(offered))
            if name != main and alias_eligible(offered.get(name), "low")
        ),
        None,
    )
    if fast:
        result["claude-haiku*"] = ModelAlias(fast, "low")
    return result


def managed_families(home):
    """Read only committed preset choices. Pending writes retain the previous choice."""
    if home:
        for record in sorted((home / ".dot_bridge").glob("claude-settings-*.json")):
            if (
                not record.is_file()
                or record.is_symlink()
                or not re.fullmatch(r"claude-settings-[0-9a-f]{64}\.json", record.name)
            ):
                continue
            try:
                saved = json.loads(record.read_bytes(), object_pairs_hook=_unique)
                if isinstance(saved, dict) and "phase" in saved:
                    saved = saved.get("previous")
                if not isinstance(saved, dict) or not isinstance(saved.get("settings"), dict):
                    continue
                families = _parse_aliases(saved.get("recommended", {}))
                if families and families.keys() <= {"claude-sonnet*", "claude-haiku*", "claude-opus*"}:
                    return families
            except (OSError, ValueError, RecursionError, ValidationError):
                continue
    return {}


def claude_preset(home, preset=None):
    return preset == "recommended" if preset else bool(managed_families(home))


def family_aliases(aliases, families, *, builtin=False):
    prefixes = tuple(name[:-1] for name in aliases if name.endswith("*"))
    rules = {
        name: target
        for name, target in families.items()
        if (builtin or name[:-1] not in aliases) and not name.startswith(prefixes)
    }
    return {**rules, **aliases}


_BUILTIN_PREFIXES = {
    "sonnet": ("claude-sonnet", "claude-3-sonnet", "claude-3-5-sonnet", "claude-3-7-sonnet"),
    "haiku": ("claude-haiku", "claude-3-haiku", "claude-3-5-haiku"),
    "opus": ("claude-opus", "claude-3-opus"),
}


def is_builtin_family(name):
    return any(name.startswith(prefixes) for prefixes in _BUILTIN_PREFIXES.values())


def builtin_families(rows, default=None, *, home=None):
    """Use supported effort levels to rank models when the catalog has no performance ranking."""
    from .agent_spec import DEFAULT_MODEL
    from .catalog import supported_efforts
    from .model_health import refused_models

    offered = _family_targets(rows, "slug")
    if home is not None:
        for slug in refused_models(home):
            offered.pop(slug, None)
    if not offered:
        return {}
    fast_model = "gpt-6.2-sol"
    efforts = {name: supported_efforts(row) for name, row in offered.items()}
    ranked = sorted(
        offered,
        key=lambda name: (
            "xhigh" not in efforts[name],
            "high" not in efforts[name],
            name == fast_model,
            name != DEFAULT_MODEL,
            name,
        ),
    )
    main = next((name for name in (default, DEFAULT_MODEL) if name in offered), ranked[0])
    result = {"claude-sonnet*": ModelAlias(main)}
    if opus := next((name for name in ranked if "high" in efforts[name]), None):
        result["claude-opus*"] = ModelAlias(opus, "high")
    if fast := next(
        (name for name in (fast_model, *reversed(ranked)) if name != main and "low" in efforts.get(name, ())),
        None,
    ):
        result["claude-haiku*"] = ModelAlias(fast, "low")
    for family, prefixes in _BUILTIN_PREFIXES.items():
        if target := result.get(f"claude-{family}*"):
            result.update((prefix + "*", target) for prefix in prefixes[1:])
    return result


def project_aliases(
    home: Path | None,
    rows: list[dict[str, Any]],
    *,
    key="slug",
    normalized=None,
    preset=None,
    default=None,
    builtin_rows=None,
):
    """Keep upstream rows intact. Patterns are discovery metadata, never picker choices."""
    aliases, builtin = profile_alias_config(home)
    configured = set(aliases)
    families = managed_families(home)
    if not families and preset == "recommended":
        families = recommended_aliases(rows, key, default)
    use_builtin = builtin and builtin_rows is not None and not families and preset != "recommended"
    if use_builtin:
        families = builtin_families(builtin_rows, default, home=home)
    aliases = family_aliases(aliases, families, builtin=use_builtin)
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
                **(
                    {
                        "source": "builtin" if use_builtin else "recommended",
                        "dot_bridge_alias": True,
                        "alias_of": alias.model,
                        **({"wire": "messages"} if use_builtin else {}),
                    }
                    if name not in configured
                    else {}
                ),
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
