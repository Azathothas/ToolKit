"""The profiles file (~/.gc_profiles.json) and the per-profile directory layout.

Shape and rules mirror ag_profile/cc_profile so the three tools read alike:
a hand-editable JSON file, validated as a whole before every write, written
atomically under a lock with a rolling backup, unknown keys preserved, and a
data directory beside it named after the file with a `.d` extension.
"""

from __future__ import annotations

import copy
import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import CONFIG_SCHEMA
from .errors import GcError, UsageError
from .fsutil import atomic_write, ensure_private_dir, locked, read_json, stamp, write_json

CONFIG_ENV = "GC_PROFILES_CONFIG"
PROFILE_ENV = "GC_PROFILE"
DEFAULT_CONFIG = "~/.gc_profiles.json"
BACKUPS_KEPT = 30

# `\Z` not `$`: `$` also matches before a final newline.
NAME_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9_-])?\Z")
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+\Z")

# Windows reserves these names for devices, with any extension (`nul.txt` is NUL too): a profile's
# directory or a session's keep-alive files named like one cannot be created there.
DEVICE_NAMES = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))})


def device_name(name: str) -> bool:
    """`name` is a Windows device name (con, nul, com1, lpt1.txt, ...), whatever its case or extension."""
    return str(name).split(".", 1)[0].strip().casefold() in DEVICE_NAMES


# Command words and a few sentinels can never name a profile or alias, so a
# bare word on the command line is never ambiguous.
RESERVED = frozenset({
    "all", "none", "default", "help", "version", "list", "ls", "show", "info", "add", "set", "remove", "rm",
    "rename", "alias", "unalias", "use", "import-ag", "path", "login", "logout", "whoami", "auth",
    "usage", "up", "start", "new", "ps", "sessions", "down", "stop", "exec", "run", "sh", "shell", "ssh",
    "ssh-config", "put", "get", "keepalive", "measure", "colab", "doctor", "ledger", "proxy", "tailscale",
    "fetch", "token", "drive", "cost", "shapes", "install",
})


@dataclass
class Profile:
    name: str
    email: str | None = None
    aliases: list[str] = field(default_factory=list)
    notes: str | None = None
    quota_project: str | None = None
    keepalive: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)


def config_path() -> Path:
    override = os.environ.get(CONFIG_ENV)
    return Path(os.path.expanduser(override or DEFAULT_CONFIG)).absolute()


def data_dir() -> Path:
    """`~/.gc_profiles.d`: profiles, ledgers, logs and backups live here."""
    path = config_path()
    return path.with_name(path.stem + ".d")


def profile_dir(name: str) -> Path:
    return data_dir() / "profiles" / name


def profile_home(name: str) -> Path:
    """The isolated home the official CLI sees as `~` for this profile."""
    return profile_dir(name) / "home"


def sessions_path(name: str) -> Path:
    return profile_home(name) / ".config" / "colab-cli" / "sessions.json"


def ledger_path() -> Path:
    return data_dir() / "ledger.jsonl"


def usage_path() -> Path:
    return data_dir() / "usage.jsonl"


def _empty() -> dict:
    return {"version": CONFIG_SCHEMA, "default": None, "settings": {}, "profiles": {}}


class Config:
    """The profiles file as read from disk, plus the digest it was read at."""

    def __init__(self, data: dict, digest: str | None, path: Path):
        self.data = data
        self.digest = digest
        self.path = path

    # ---- reading -------------------------------------------------------------------------

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        path = path or config_path()
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return cls(_empty(), None, path)
        data = read_json(path)
        if not isinstance(data, dict):
            raise GcError("config_invalid", f"{path} must hold a JSON object.")
        version = data.get("version", CONFIG_SCHEMA)
        if not isinstance(version, int) or version > CONFIG_SCHEMA:
            raise GcError("config_newer", f"{path} has schema version {version!r}; this gc_profile reads "
                          f"{CONFIG_SCHEMA}.", hint="Upgrade gc_profile; the file is left untouched.")
        data.setdefault("version", CONFIG_SCHEMA)
        data.setdefault("default", None)
        data.setdefault("settings", {})
        data.setdefault("profiles", {})
        # Reserved words are refused when a name is written, not when the file
        # is read: a future command word must not lock users out of their file.
        problems = validate(data, reserved=False)
        if problems:
            raise GcError("config_invalid", f"{path} is invalid: " + "; ".join(problems),
                          hint="Fix the file by hand; gc_profile never rewrites an invalid file.")
        return cls(data, hashlib.sha256(raw).hexdigest(), path)

    @property
    def profiles(self) -> dict[str, dict]:
        return self.data["profiles"]

    @property
    def settings(self) -> dict:
        return self.data["settings"]

    @property
    def default(self) -> str | None:
        return self.data.get("default")

    def profile(self, name: str) -> Profile:
        entry = self.profiles[name]
        return Profile(
            name=name,
            email=entry.get("email"),
            aliases=list(entry.get("aliases") or []),
            notes=entry.get("notes"),
            quota_project=entry.get("quotaProject"),
            keepalive=dict(entry.get("keepalive") or {}),
            raw=entry,
        )

    def all_profiles(self) -> list[Profile]:
        return [self.profile(name) for name in self.profiles]

    def resolve(self, word: str | None) -> Profile:
        """Name, alias or email, case-insensitive; None means the default."""
        if word is None:
            word = os.environ.get(PROFILE_ENV) or self.default
            if word is None:
                if len(self.profiles) == 1:
                    return self.profile(next(iter(self.profiles)))
                if not self.profiles:
                    raise GcError("no_profiles", "No profiles exist yet.",
                                  hint="Run: gc_profile add NAME --email YOU@example.com  (or: gc_profile import-ag acct1-pro)")
                raise UsageError("No default profile is set and several exist.",
                                 hint="Pass -p NAME, set GC_PROFILE, or run: gc_profile use NAME")
        folded = word.casefold()
        for name in self.profiles:
            if name.casefold() == folded:
                return self.profile(name)
        hits = []
        for name, entry in self.profiles.items():
            aliases = [a.casefold() for a in entry.get("aliases") or []]
            email = (entry.get("email") or "").casefold()
            if folded in aliases or (email and folded == email):
                hits.append(name)
        if len(hits) == 1:
            return self.profile(hits[0])
        if len(hits) > 1:
            raise GcError("profile_ambiguous", f"'{word}' matches several profiles: {', '.join(hits)}.",
                          hint="Use the profile name.")
        known = ", ".join(sorted(self.profiles)) or "none"
        raise GcError("profile_not_found", f"No profile matches '{word}'. Known: {known}.",
                      hint="List them with: gc_profile list")

    # ---- writing -------------------------------------------------------------------------

    def save(self, reason: str) -> bool:
        """Validate, back up and atomically replace the file. Returns False when unchanged."""
        problems = validate(self.data)
        if problems:
            raise GcError("config_invalid", "Refusing to write an invalid profiles file: " + "; ".join(problems))
        text = (_dumps(self.data)).encode("utf-8")
        target = _resolve_link(self.path)
        with locked(data_dir() / "config.lock"):
            try:
                current = target.read_bytes()
            except FileNotFoundError:
                current = None
            current_digest = hashlib.sha256(current).hexdigest() if current is not None else None
            if current_digest != self.digest:
                raise GcError("config_changed", f"{self.path} changed since it was read.",
                              hint="Retry the command; another process edited the file.")
            if current == text:
                return False
            ensure_private_dir(data_dir())
            if current is not None:
                _backup(current, reason)
            atomic_write(target, text)
            if target.read_bytes() != text:
                raise GcError("config_write_failed", f"{target} did not read back as written.")
        self.digest = hashlib.sha256(text).hexdigest()
        return True

    # ---- mutations (callers save) --------------------------------------------------------

    def add(self, name: str, *, email: str | None, aliases: list[str], notes: str | None = None) -> None:
        if name in self.profiles:
            raise GcError("profile_exists", f"Profile '{name}' already exists.")
        entry: dict[str, Any] = {}
        if email:
            entry["email"] = email
        entry["aliases"] = aliases
        if notes:
            entry["notes"] = notes
        self.profiles[name] = entry
        if self.default is None:
            self.data["default"] = name

    def remove(self, name: str) -> None:
        del self.profiles[name]
        if self.default == name:
            self.data["default"] = next(iter(self.profiles), None)

    def rename(self, old: str, new: str) -> None:
        if new in self.profiles:
            raise GcError("profile_exists", f"Profile '{new}' already exists.")
        self.data["profiles"] = {(new if k == old else k): v for k, v in self.profiles.items()}
        if self.default == old:
            self.data["default"] = new


def validate(data: dict, *, reserved: bool = True) -> list[str]:
    problems: list[str] = []
    profiles = data.get("profiles")
    if not isinstance(profiles, dict):
        return ["'profiles' must be an object"]
    if not isinstance(data.get("settings", {}), dict):
        problems.append("'settings' must be an object")
    seen: dict[str, str] = {}
    for name, entry in profiles.items():
        where = f"profile '{name}'"
        if not NAME_RE.match(name or ""):
            problems.append(f"{where}: name must match {NAME_RE.pattern}")
        if reserved and name.casefold() in RESERVED:
            problems.append(f"{where}: '{name}' is a reserved word")
        if reserved and device_name(name):
            problems.append(f"{where}: '{name}' is a Windows device name (its directory could not be made there)")
        if not isinstance(entry, dict):
            problems.append(f"{where}: must be an object")
            continue
        for word in [name] + list(entry.get("aliases") or []):
            key = str(word).casefold()
            if key in seen and seen[key] != name:
                problems.append(f"{where}: '{word}' is already used by '{seen[key]}'")
            seen[key] = name
        aliases = entry.get("aliases", [])
        if not isinstance(aliases, list) or not all(isinstance(a, str) for a in aliases):
            problems.append(f"{where}: 'aliases' must be a list of strings")
        else:
            for alias in aliases:
                if not NAME_RE.match(alias) or (reserved and alias.casefold() in RESERVED):
                    problems.append(f"{where}: alias '{alias}' is not a valid, unreserved name")
        email = entry.get("email")
        if email is not None and (not isinstance(email, str) or not EMAIL_RE.match(email)):
            problems.append(f"{where}: 'email' is not an email address")
        if email:
            key = email.casefold()
            if key in seen and seen[key] != name:
                problems.append(f"{where}: email '{email}' is already used by '{seen[key]}'")
            seen[key] = name
        if entry.get("backend") not in (None, "tunnel", "public", "auto"):
            problems.append(f"{where}: 'backend' must be tunnel, public or auto")
        for key in ("notes", "quotaProject"):
            if entry.get(key) is not None and not isinstance(entry.get(key), str):
                problems.append(f"{where}: '{key}' must be a string")
        if entry.get("keepalive") is not None and not isinstance(entry.get("keepalive"), dict):
            problems.append(f"{where}: 'keepalive' must be an object")
        cap = entry.get("maxRuntimes")
        if cap is not None and (not isinstance(cap, int) or isinstance(cap, bool) or cap < 0):
            problems.append(f"{where}: 'maxRuntimes' must be a whole number, 0 or more")
    default = data.get("default")
    if default is not None and default not in profiles:
        problems.append(f"default '{default}' is not a profile")
    return problems


def _dumps(data: dict) -> str:
    import json

    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _resolve_link(path: Path) -> Path:
    # A symlinked profiles file stays a symlink: write through to its target.
    try:
        return path.resolve(strict=True) if path.is_symlink() else path
    except OSError:
        return path


def _backup(content: bytes, reason: str) -> None:
    folder = ensure_private_dir(data_dir() / "backups")
    safe = re.sub(r"[^a-z0-9-]+", "-", reason.lower()).strip("-") or "write"
    atomic_write(folder / f"gc_profiles.{stamp()}.{safe}.json", content)
    backups = sorted(folder.glob("gc_profiles.*.json"))
    for old in backups[:-BACKUPS_KEPT]:
        try:
            old.unlink()
        except OSError:
            pass


def ensure_profile_layout(name: str) -> Path:
    """Create the private profile tree and pin the official CLI's settings in it."""
    root = ensure_private_dir(profile_dir(name))
    ensure_private_dir(root / "secrets")
    home = ensure_private_dir(profile_home(name))
    colab_dir = ensure_private_dir(home / ".config" / "colab-cli")
    settings = colab_dir / "settings.json"
    current = read_json(settings, default={}) if settings.exists() else {}
    if not isinstance(current, dict):
        current = {}
    # The pinned CLI must not phone PyPI for update notices on every command:
    # gc_profile owns the version through uv.lock.
    wanted = copy.deepcopy(current)
    wanted["enable_update_check"] = False
    if wanted != current or not settings.exists():
        write_json(settings, wanted, private=True)
    return root
