# SPDX-License-Identifier: 0BSD
"""Validate the JSON Schema subset published by the bridge before dispatch."""

import math
import re
from typing import Any

from .asb import MIN_MODEL_CONTEXT_WINDOW, _validate_context_window, known_efforts, max_context_window
from .errors import BridgeError, ValidationError
from .model_aliases import alias_eligible, choices, profile_aliases, resolve_model

# `x-catalog` marks a value whose accepted set comes from the model catalog at call time (asb.known_efforts,
# asb.max_context_window: the one fallback raised by any catalog row or wire.json), so a published schema
# never freezes an effort list or a window maximum. JSON Schema ignores unknown keywords.
WINDOW = {
    "oneOf": [
        {"type": "integer", "minimum": MIN_MODEL_CONTEXT_WINDOW, "x-catalog": "context_window"},
        {"const": "default"},
    ],
    "description": "Tokens; the upper bound is the catalog's largest window (see dot_models).",
}
EFFORT = {"type": "string", "x-catalog": "effort", "description": "A reasoning effort the catalog offers."}
TASK = {
    "type": "object",
    "additionalProperties": False,
    "required": ["project_id", "prompt"],
    "properties": {
        "project_id": {"type": "string", "minLength": 1},
        "prompt": {"type": "string", "minLength": 1},
        "plane": {"type": "string", "enum": ["room", "subagent"]},
        "dot": {"type": "string"},
        "model": {"type": "string"},
        "effort": EFFORT,
        "service_tier": {"type": "string"},
        "context_window": WINDOW,
        "model_context_window": WINDOW,
        "ephemeral": {"type": "boolean", "default": False},
        "fallback_plane": {"type": "string", "enum": ["none", "room"]},
        "timeout": {"type": "number", "minimum": 1, "maximum": 600},
    },
}


def _bounds(schema, low, high, start=""):
    if low in schema and high in schema:
        return f"{start}{schema[low]} to {schema[high]}"
    return f"at least {schema[low]}" if low in schema else f"at most {schema[high]}" if high in schema else "a number"


def check(value: Any, schema: dict, field: str = "arguments", *, hidden: tuple[str, ...] = ()) -> None:
    if "oneOf" in schema:
        for choice in schema["oneOf"]:
            try:
                check(value, choice, field)
                return
            except ValidationError:
                continue
        raise ValidationError(
            f"Invalid {field}. Expected an integer from {MIN_MODEL_CONTEXT_WINDOW} to {max_context_window()} "
            "or 'default'."
        )
    kind = schema.get("type")
    types = {
        "string": (str,),
        "integer": (int,),
        "boolean": (bool,),
        "number": (int, float),
        "object": (dict,),
        "array": (list,),
    }
    if kind in types and type(value) not in types[kind]:
        raise ValidationError(f"Invalid {field}. Expected {kind}.")
    if ("enum" in schema and value not in schema["enum"]) or ("const" in schema and value != schema["const"]):
        allowed = ", ".join(map(str, schema.get("enum") or [schema.get("const")]))
        raise ValidationError(f"Unsupported value for {field}. Use one of {allowed}.")
    catalog = schema.get("x-catalog")
    if catalog == "effort" and value.strip().lower() not in known_efforts():
        raise ValidationError(f"Unsupported value for {field}. Check dot_models.", code="unsupported_effort")
    if catalog == "context_window":
        _validate_context_window(value)
    if kind == "object":
        props = schema.get("properties", {})
        for key in schema.get("required", ()):
            if key not in value:
                raise ValidationError(f"Missing {field}.{key}.")
        for key, item in value.items():
            if key in props:
                check(item, props[key], f"{field}.{key}")
            elif schema.get("additionalProperties") is False:
                hint = " Set workspace on dot_project_run or the fanout itself." if key == "workspace" else ""
                names = ", ".join(name for name in props if name not in hidden)
                known = f" It takes {names}." if names else " It takes none."
                raise ValidationError(f"Unknown option {field}.{key}.{hint or known}")
    elif kind == "array":
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", math.inf):
            if field.endswith(".outputs"):
                raise ValidationError(
                    f"{field} accepts {schema.get('minItems', 1)} to {schema['maxItems']} paths. "
                    "For a fresh declaration, start a new assignment and omit outputs."
                )
            raise ValidationError(f"{field} takes {_bounds(schema, 'minItems', 'maxItems')} items.")
        for i, item in enumerate(value):
            check(item, schema.get("items", {}), f"{field}[{i}]")
    elif kind == "string":
        if len(value.strip()) < schema.get("minLength", 0):
            least = schema["minLength"]
            raise ValidationError(
                f"{field} must not be empty." if least == 1 else f"{field} needs at least {least} characters."
            )
        if schema.get("pattern") and not re.fullmatch(schema["pattern"], value):
            raise ValidationError(f"Invalid format for {field}.")
    elif kind in ("number", "integer") and (
        (isinstance(value, float) and not math.isfinite(value))
        or not schema.get("minimum", -math.inf) <= value <= schema.get("maximum", math.inf)
    ):
        raise ValidationError(f"{field} must be {_bounds(schema, 'minimum', 'maximum', 'from ')}.")


def check_dot_tier(tier) -> None:
    """Dot cannot confirm a speed tier. Refuse before starting work or a stream."""
    if tier not in (None, "default", "auto"):
        raise ValidationError(
            "Dot routes cannot confirm Fast. Omit service_tier or use default.", code="unsupported_service_tier"
        )


def check_assignment_names(name, assignments):
    seen = {name: "name"}
    for index, member in enumerate(assignments):
        field = f"assignments[{index}].name"
        if member in seen:
            raise ValidationError(
                f"{field} and {seen[member]} both specify {member!r}. Use distinct names when you call worker_spawn."
            )
        seen[member] = field


def assignment_setting(index, item, setting, *defaults):
    """Keep the caller's assignment location on either backend's catalog errors."""
    try:
        return setting(item, *defaults)
    except BridgeError as exc:
        if not isinstance(exc, ValidationError) and exc.code != "context_window_too_small":
            raise
        message = f"assignments[{index}] ({item['name']!r}). {exc} Call worker_spawn with a valid setting."
        error = ValidationError if isinstance(exc, ValidationError) else BridgeError
        raise error(message, code=exc.code, details=exc.details) from exc


def codex_settings(resolver, args, home):
    """Resolve each original name once, including inherited aliases and their pins."""
    aliases = profile_aliases(home)

    def setting(item, default_effort):
        original = item.get("model", args.get("model"))
        model, effort, window, mapping = resolve_model(
            aliases,
            original,
            item.get("effort", default_effort),
            item.get("context_window", args.get("context_window")),
        )
        resolved = check_model(
            resolver, model, effort, window, args.get("service_tier"), resolved_aliases=aliases, mapping=mapping
        )
        return resolved, mapping

    defaults, alias = setting({}, args.get("effort"))
    helpers = {}
    for index, item in enumerate(args.get("assignments") or [{"name": args["name"]}]):
        current, mapping = defaults, alias
        if any(key in item for key in ("model", "effort", "context_window")):
            current, mapping = assignment_setting(index, item, setting, defaults[1])
        if current != defaults or mapping:
            own = dict(zip(("model", "effort", "context_window"), current, strict=True))
            if mapping:
                own["model_alias"] = mapping
            helpers[item["name"]] = own
    return *defaults, helpers


def check_model(resolver, model, effort, window, tier, *, resolved_aliases=None, mapping=None, resolved_settings=False):
    """Validate explicit choices against the same catalog that selects defaults."""
    for name, value in (("model", model), ("effort", effort), ("service_tier", tier)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValidationError(f"Invalid {name}. Expected a nonempty string.")
    from pathlib import Path

    aliases = resolved_aliases
    if resolved_settings:
        aliases = {}
    elif aliases is None:
        home = getattr(getattr(getattr(resolver, "backend", None), "auth", None), "codex_home", None)
        aliases = profile_aliases(home) if isinstance(home, Path) else {}
        model, effort, window, mapping = resolve_model(aliases, model, effort, window)
    catalog = resolver.get_catalog() if effort else []
    offered = {e for m in catalog or [] for e in (m.get("supported_efforts") or ()) if isinstance(e, str)}
    if effort and effort.lower() not in known_efforts() | offered:
        valid = ", ".join(sorted(known_efforts() | offered))
        raise ValidationError(f"Unsupported effort {effort!r}. Choose from: {valid}.")
    if window is not None:
        check(window, WINDOW, "context_window")
    resolved = resolver.resolve(model=model, effort=effort, context_window=window)
    if not any((model, effort, tier, window)):
        return resolved
    catalog = resolver.get_catalog()
    entry = next((m for m in catalog if m.get("id") == resolved[0]), {})
    if model and (catalog or aliases) and not entry:
        visible = [m["id"] for m in catalog if m.get("id") and alias_eligible(m)]
        raise ValidationError(f"Unknown model {model!r}. " + choices(visible, aliases))
    if mapping and not alias_eligible(entry, effort, window if isinstance(window, int) else None):
        raise ValidationError("The alias target or its settings are unavailable.")
    efforts = entry.get("supported_efforts")
    if effort and efforts and effort.lower() not in efforts:
        raise ValidationError(f"Unsupported effort for model. Choose from {', '.join(efforts)}.")
    if tier and tier not in (entry.get("service_tiers") or ("default", "fast", "priority", "flex", "auto")):
        raise ValidationError("Unsupported service_tier for model. Check dot_models.")
    maximum = entry.get("max_context_window")
    if isinstance(window, int) and maximum and window > maximum:
        raise ValidationError("context_window exceeds the selected model's maximum.")
    return resolved
