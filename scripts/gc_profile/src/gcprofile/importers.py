"""Import account metadata (name, email, aliases) from ag_profile / cc_profile.

Only the identity fields are read. Directories, env, args and anything that
could carry a credential are left behind: a Colab profile shares nothing with
an Antigravity or Claude profile except which Google account it is.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .config import NAME_RE, RESERVED, Config, device_name
from .errors import GcError

SOURCES = {
    "ag": ("AG_PROFILES_CONFIG", "~/.ag_profiles.json"),
    "cc": ("CC_PROFILES_CONFIG", "~/.cc_profiles.json"),
}


def source_path(kind: str, override: str | None = None) -> Path:
    env, default = SOURCES[kind]
    return Path(os.path.expanduser(override or os.environ.get(env) or default))


def read_source(path: Path) -> dict[str, dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise GcError("import_source_missing", f"{path} does not exist.") from None
    except (OSError, json.JSONDecodeError) as error:
        raise GcError("import_source_invalid", f"{path} is not readable JSON: {error}") from None
    profiles = data.get("profiles") if isinstance(data, dict) else None
    if not isinstance(profiles, dict):
        raise GcError("import_source_invalid", f"{path} has no 'profiles' object.")
    return {name: entry for name, entry in profiles.items() if isinstance(entry, dict)}


def plan(config: Config, source: dict[str, dict], wanted: list[str] | None) -> list[dict]:
    """Decide what each selected source profile becomes. Nothing is written here."""
    selected: list[tuple[str, dict]] = []
    if wanted:
        for word in wanted:
            folded = word.casefold()
            hits = [(n, e) for n, e in source.items()
                    if n.casefold() == folded or folded in [a.casefold() for a in e.get("aliases") or []]
                    or (e.get("email") or "").casefold() == folded]
            if not hits:
                raise GcError("import_not_found", f"No source profile matches '{word}'.",
                              hint="Known: " + ", ".join(sorted(source)))
            if len(hits) > 1:
                raise GcError("import_ambiguous", f"'{word}' matches several source profiles.")
            selected.append(hits[0])
    else:
        selected = list(source.items())

    actions = []
    for name, entry in selected:
        email = entry.get("email") if isinstance(entry.get("email"), str) else None
        aliases = [a for a in entry.get("aliases") or [] if isinstance(a, str)]
        target = name
        # ag_profile's virtual "default" profile (and any reserved word) gets
        # its first usable alias as the name instead.
        if target.casefold() in RESERVED or not NAME_RE.match(target) or device_name(target):
            usable = [a for a in aliases if NAME_RE.match(a) and a.casefold() not in RESERVED and not device_name(a)]
            if not usable:
                actions.append({"source": name, "action": "skip", "reason": "no usable name"})
                continue
            target = usable[0]
            aliases = [a for a in aliases if a != target]
        aliases = [a for a in aliases if NAME_RE.match(a) and a.casefold() not in RESERVED]
        existing = _match_existing(config, target, email)
        if existing:
            current = config.profiles[existing]
            merged = list(dict.fromkeys((current.get("aliases") or []) + aliases))
            changes = {}
            if merged != (current.get("aliases") or []):
                changes["aliases"] = merged
            if email and not current.get("email"):
                changes["email"] = email
            actions.append({"source": name, "target": existing,
                            "action": "update" if changes else "unchanged", "changes": changes})
        else:
            actions.append({"source": name, "target": target, "action": "add", "email": email, "aliases": aliases})
    return actions


def _match_existing(config: Config, name: str, email: str | None) -> str | None:
    if name in config.profiles:
        return name
    if email:
        for existing, entry in config.profiles.items():
            if (entry.get("email") or "").casefold() == email.casefold():
                return existing
    return None


def apply(config: Config, actions: list[dict], kind: str) -> None:
    for action in actions:
        if action["action"] == "add":
            taken = {w.casefold() for n, e in config.profiles.items() for w in [n] + list(e.get("aliases") or [])}
            aliases = [a for a in action["aliases"] if a.casefold() not in taken]
            config.add(action["target"], email=action["email"], aliases=aliases,
                       notes=f"imported from {kind}_profile '{action['source']}'")
        elif action["action"] == "update":
            config.profiles[action["target"]].update(action["changes"])
