"""Multi-profile discovery and strict CODEX_HOME isolation.

Reads cg_profile configuration from CG_PROFILES_CONFIG or ~/.cg_profiles.json.
Never silently falls back to ~/.codex when an explicit --codex-home is missing.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ProfileIsolationError, ValidationError
from .registry import process as bridge_env


def _expand_path(raw: str) -> Path:
    expanded = os.path.expandvars(os.path.expanduser(raw.strip()))
    return Path(expanded).resolve()


def has_auth_file(codex_home: Path) -> bool:
    return (codex_home / "auth.json").is_file()


def _setup(home):
    from .post_install import sign_in_step

    return f"Run `{sign_in_step(home, None).command}`."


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


@dataclass(frozen=True)
class ProfileInfo:
    name: str
    codex_home: Path
    email: str | None = None
    aliases: tuple[str, ...] = ()
    user_data_dir: Path | None = None
    share_codex_home: bool = False
    is_default: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "codex_home": str(self.codex_home),
            "email": self.email,
            "aliases": list(self.aliases),
            "user_data_dir": str(self.user_data_dir) if self.user_data_dir else None,
            "share_codex_home": self.share_codex_home,
            "is_default": self.is_default,
            "auth_exists": has_auth_file(self.codex_home),
        }


@dataclass(frozen=True)
class ProfileContext:
    """Resolved execution profile with explicit isolation boundaries."""

    name: str
    codex_home: Path
    source: str
    email: str | None = None
    locked_codex_home: Path | None = None
    allow_cross_profile: bool = False
    config_path: Path | None = None
    discovered: tuple[ProfileInfo, ...] = field(default_factory=tuple)

    def resolve_target(self, requested_profile: str | None = None) -> ProfileContext:
        """Resolve a per-call profile override, enforcing isolation rules."""
        if not requested_profile:
            return self
        profile_map = _index_profiles(self.discovered)
        target = profile_map.get(requested_profile.casefold())
        if target is None:
            known = sorted({p.name for p in self.discovered})
            raise ProfileIsolationError(
                f"Unknown profile {requested_profile!r}. Known profiles: {known}. dot_bridge profiles lists them."
            )
        anchor_home = self.locked_codex_home or self.codex_home
        same_home = _paths_equal(target.codex_home, anchor_home)
        if not same_home and not self.allow_cross_profile:
            raise ProfileIsolationError(
                f"Cross-profile access to {target.name!r} is disabled (bound to {self.name!r}). "
                "Start with --allow-cross-profile to permit targeting other profiles."
            )
        if not target.codex_home.is_dir():
            raise ProfileIsolationError(
                f"Target profile {target.name!r} CODEX_HOME does not exist: {target.codex_home}. {_setup(target.codex_home)}"
            )
        return ProfileContext(
            name=target.name,
            codex_home=target.codex_home,
            source=f"profile:{target.name}",
            email=target.email,
            locked_codex_home=self.locked_codex_home,
            allow_cross_profile=self.allow_cross_profile,
            config_path=self.config_path,
            discovered=self.discovered,
        )


def _paths_equal(a: Path, b: Path) -> bool:
    return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))


def _index_profiles(profiles: tuple[ProfileInfo, ...]) -> dict[str, ProfileInfo]:
    index: dict[str, ProfileInfo] = {}
    for prof in profiles:
        index[prof.name.casefold()] = prof
        for alias in prof.aliases:
            index[alias.casefold()] = prof
    return index


def discover_profiles(
    config_path: str | Path | None = None,
    *,
    require_config_exists: bool = False,
) -> tuple[ProfileInfo, ...]:
    """Discover configured cg_profile entries plus the default ~/.codex profile."""
    cfg_path = cg_profiles_config_path(config_path)
    default_home = default_codex_home()
    profiles: list[ProfileInfo] = []
    seen_default = False

    if require_config_exists and not cfg_path.is_file():
        raise ValidationError(f"Configured cg_profile file does not exist: {cfg_path}")

    if cfg_path.is_file():
        try:
            from .fileio import read_shared

            raw_text = read_shared(cfg_path, encoding="utf-8-sig")
            data = json.loads(raw_text)
        except (OSError, ValueError) as exc:
            raise ValidationError(f"Failed to read cg_profile config {cfg_path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValidationError(f"cg_profile config {cfg_path} must be a JSON object.")

        root_raw = data.get("root") or "~/cg-profiles"
        root_dir = _expand_path(str(root_raw))
        raw_profiles = data.get("profiles")
        if isinstance(raw_profiles, dict):
            for name, entry in raw_profiles.items():
                if not isinstance(entry, dict):
                    continue
                is_default = name == "default"
                if is_default:
                    seen_default = True
                share = bool(entry.get("shareCodexHome", False))
                user_data_raw = entry.get("userDataDir")
                user_data_dir = (
                    _expand_path(str(user_data_raw))
                    if user_data_raw
                    else (None if is_default else (root_dir / name).resolve())
                )
                codex_home_raw = entry.get("codexHomeDir")
                if codex_home_raw:
                    codex_home = _expand_path(str(codex_home_raw))
                elif is_default or share:
                    codex_home = default_home
                elif user_data_dir is not None:
                    codex_home = (user_data_dir / ".codex").resolve()
                else:
                    codex_home = default_home

                aliases_raw = entry.get("aliases") or []
                aliases = tuple(str(a) for a in aliases_raw if isinstance(a, str) and a.strip())
                email = entry.get("email") if isinstance(entry.get("email"), str) else None
                profiles.append(
                    ProfileInfo(
                        name=str(name),
                        codex_home=codex_home,
                        email=email,
                        aliases=aliases,
                        user_data_dir=user_data_dir,
                        share_codex_home=share,
                        is_default=is_default,
                    )
                )

    if not seen_default:
        profiles.insert(
            0,
            ProfileInfo(
                name="default",
                codex_home=default_home,
                is_default=True,
            ),
        )
    return tuple(profiles)


def resolve_profile(
    *,
    codex_home: str | Path | None = None,
    profile: str | None = None,
    allow_cross_profile: bool = False,
    require_existing_codex_home: bool = True,
    strict_profile_mode: bool = False,
    config_path: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> ProfileContext:
    """Resolve active profile & CODEX_HOME with strict isolation guarantees.

    Precedence:
    1. Explicit --codex-home (never silently falls back to ~/.codex if missing)
    2. Explicit --profile (in strict_profile_mode such as MCP/serve, refused if it
       conflicts with an explicit --codex-home unless --allow-cross-profile)
    3. CODEX_HOME environment variable (never silently falls back if set and missing)
    4. Default ~/.codex
    """
    environ = env if env is not None else bridge_env
    cfg_path = cg_profiles_config_path(config_path)
    discovered = discover_profiles(cfg_path, require_config_exists=config_path is not None)
    index = _index_profiles(discovered)

    if codex_home is not None and str(codex_home).strip():
        resolved_home = _expand_path(str(codex_home))
        if require_existing_codex_home and not resolved_home.is_dir():
            raise ProfileIsolationError(
                f"Configured --codex-home does not exist: {resolved_home}. Refusing to fall back to ~/.codex. {_setup(resolved_home)}"
            )
        matched = _find_by_codex_home(discovered, resolved_home)
        if profile:
            req = index.get(profile.casefold())
            if req is None:
                raise ProfileIsolationError(f"Unknown profile {profile!r}. dot_bridge profiles lists them.")
            if not _paths_equal(req.codex_home, resolved_home):
                raise ProfileIsolationError(
                    f"--codex-home ({resolved_home}) and --profile {profile!r} ({req.codex_home}) conflict. "
                    "Omit one of the conflicting flags."
                )
        return ProfileContext(
            name=matched.name if matched else resolved_home.name,
            codex_home=resolved_home,
            source="flag:--codex-home",
            email=matched.email if matched else None,
            locked_codex_home=resolved_home,
            allow_cross_profile=allow_cross_profile,
            config_path=cfg_path,
            discovered=discovered,
        )

    if profile is not None and profile.strip():
        target = index.get(profile.casefold())
        if target is None:
            known = sorted({p.name for p in discovered})
            raise ProfileIsolationError(
                f"Unknown profile {profile!r}. Known profiles: {known}. dot_bridge profiles lists them."
            )
        if require_existing_codex_home and not target.codex_home.is_dir():
            raise ProfileIsolationError(
                f"Profile {target.name!r} CODEX_HOME does not exist: {target.codex_home}. "
                f"Refusing to fall back to ~/.codex. {_setup(target.codex_home)}"
            )
        return ProfileContext(
            name=target.name,
            codex_home=target.codex_home,
            source=f"flag:--profile:{target.name}",
            email=target.email,
            locked_codex_home=target.codex_home,
            allow_cross_profile=allow_cross_profile,
            config_path=cfg_path,
            discovered=discovered,
        )

    env_home = environ.get("CODEX_HOME")
    if env_home and env_home.strip():
        resolved_home = _expand_path(env_home)
        if require_existing_codex_home and not resolved_home.is_dir():
            raise ProfileIsolationError(
                f"CODEX_HOME environment variable points to a missing directory: {resolved_home}. "
                f"Refusing to fall back to ~/.codex. {_setup(resolved_home)}"
            )
        matched = _find_by_codex_home(discovered, resolved_home)
        return ProfileContext(
            name=matched.name if matched else resolved_home.name,
            codex_home=resolved_home,
            source="env:CODEX_HOME",
            email=matched.email if matched else None,
            locked_codex_home=resolved_home,
            allow_cross_profile=allow_cross_profile,
            config_path=cfg_path,
            discovered=discovered,
        )

    fallback_home = default_codex_home()
    matched = _find_by_codex_home(discovered, fallback_home)
    return ProfileContext(
        name=matched.name if matched else "default",
        codex_home=fallback_home,
        source="default:~/.codex",
        email=matched.email if matched else None,
        locked_codex_home=fallback_home if strict_profile_mode else None,
        allow_cross_profile=allow_cross_profile,
        config_path=cfg_path,
        discovered=discovered,
    )


def _find_by_codex_home(profiles: tuple[ProfileInfo, ...], codex_home: Path) -> ProfileInfo | None:
    for prof in profiles:
        if _paths_equal(prof.codex_home, codex_home):
            return prof
    return None


@dataclass(frozen=True)
class Member:
    """Only the operator's pool resolver may construct a cross-home target."""

    profile: ProfileContext
    account: str
    workspace: str | None = None

    def verify_account(self, account_id: str) -> None:
        """Detect a different login on an already resolved member's client."""
        from hashlib import sha256

        if not account_id or sha256(account_id.strip().casefold().encode()).hexdigest() != self.account:
            raise ProfileIsolationError("The configured Dot account changed. Reload the pool.")


@dataclass(frozen=True)
class ModelRoute:
    first_choice: str
    model: str
    effort: str


@dataclass(frozen=True)
class PoolConfig:
    id: str
    revision: str
    members: tuple[Member, ...]
    principals: frozenset[str]
    probe: bool
    root: Path
    labels: tuple[str, ...] = ()
    model_routes: dict[str, ModelRoute] = field(default_factory=dict)


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValidationError("Duplicate field in Dot pool configuration.")
    return obj


def _labels(values: Any) -> list[str]:
    if (
        not isinstance(values, list)
        or not values
        or not all(isinstance(v, str) and v and v == v.strip() and v != "*" for v in values)
    ):
        raise ValidationError("Dot pool members and principals must be nonempty lists of explicit names.")
    if len(set(values)) != len(values):
        raise ValidationError("Duplicate Dot pool entry.")
    return values


class _MemberSignedOut(ProfileIsolationError):
    """Nothing in this home says which account it had."""

    context: ProfileContext


def _pool_member(base: ProfileContext, name: str, *, by_user=False) -> Member:
    from hashlib import sha256

    from .auth import AuthManager, load_auth_file
    from .errors import AuthError

    matches = [p for p in base.discovered if any(name.casefold() == label.casefold() for label in (p.name, *p.aliases))]
    if len(matches) != 1 or not matches[0].codex_home.is_dir():
        raise ProfileIsolationError(
            f"Cannot resolve pool member {name!r} to one existing home. Check dot_bridge profiles --json."
        )
    info = matches[0]
    home = info.codex_home.resolve(strict=True)
    # Do not inherit the server's allow_cross_profile flag, profile index or aliases.
    ctx = ProfileContext(info.name, home, "dot-pool", info.email, home, discovered=(info,))
    try:
        creds = AuthManager(home).read(refresh_if_expired=False) if by_user else load_auth_file(home)
    except AuthError:
        unknown = _MemberSignedOut(f"Pool member {info.name!r} has no usable sign-in. {_setup(home)}")
        unknown.context = ctx
        raise unknown from None
    account = creds.account_id.strip().casefold()
    claim = creds.claims.chatgpt_account_id
    if not account or (claim and claim.strip().casefold() != account):
        raise ProfileIsolationError("Inconsistent Dot pool account identity.")
    workspace = sha256(account.encode()).hexdigest()
    if by_user:
        from .dot_limits import identity

        pair = identity(creds)
        if not pair:
            raise ProfileIsolationError("Workspace-user pools require matching workspace and user claims.")
        return Member(ctx, sha256(pair.encode()).hexdigest(), workspace)
    return Member(ctx, workspace)


def _pool_members(
    base: ProfileContext, names: list[str], root: Path, *, by_user: bool, require_sign_in: bool
) -> tuple[Member, ...]:
    """A member that lost its sign-in keeps the account that the last start of this pool saw. The others go on
    serving, its conversations stay its own, and each request still compares the login itself with that account."""
    from .affinity import known_member

    members, unknown = [], None
    for name in names:
        try:
            members.append(_pool_member(base, name, by_user=by_user))
        except _MemberSignedOut as exc:
            unknown = exc
            known = known_member(root, exc.context.codex_home)
            if not known or bool(known[1]) != by_user:
                raise
            members.append(Member(exc.context, *known))
    if require_sign_in and all(signed_out(m.profile.codex_home) for m in members):
        if unknown:
            raise unknown
        raise ProfileIsolationError(f"No pool member has a usable sign-in. {_setup(members[0].profile.codex_home)}")
    return tuple(members)


def signed_out(home: Path) -> bool:
    """Only a new sign-in makes this home usable again: it has no login, or the service refused the present one."""
    from .auth import load_auth_file, revoked_sign_in
    from .errors import BridgeError

    try:
        load_auth_file(home)
    except (BridgeError, OSError, ValueError):
        return True
    return bool(revoked_sign_in(home))


def signed_out_pool_members(base: ProfileContext) -> dict[str, Path]:
    """Profile name and home of each member that needs a sign-in, for the pools that ran here in the last week."""
    import time
    from hashlib import sha256

    index, found = _index_profiles(base.discovered), {}
    folder = base.codex_home / ".dot_bridge"
    for entry in _pool_entries(folder / "dot-pools.json", creating=True):
        try:
            state = folder / "pools" / sha256(entry["id"].encode()).hexdigest() / "affinity.sqlite3"
            if state.stat().st_mtime < time.time() - 7 * 86400:
                continue
            members = [index.get(name.casefold()) for name in entry["members"]]
        except (OSError, AttributeError, KeyError, TypeError):
            continue
        found.update((m.name, m.codex_home) for m in members if m and signed_out(m.codex_home))
    return found


MANAGED_PRINCIPAL = "managed-gateway"


def validate_pool_name(name: str) -> None:
    import re

    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name):
        raise ValidationError("Invalid managed Dot pool name.")


POOL_CONSENT = (
    "History sharing is inside dot_bridge only. On failover, dot_bridge sends this conversation's history "
    "to the other member's account as that user's own private thread. Nothing is shared in the ChatGPT workspace."
)


def _pool_entries(path: Path, *, creating=False) -> list[dict[str, Any]]:
    try:
        from .fileio import read_shared

        pools = json.loads(read_shared(path, encoding="utf-8-sig"), object_pairs_hook=_unique_fields)
    except FileNotFoundError:
        if creating:
            return []
        raise ValidationError("Cannot read Dot pool configuration.") from None
    except (OSError, ValueError):
        raise ValidationError("Cannot read Dot pool configuration.") from None
    if not isinstance(pools, list):
        raise ValidationError("Expected an array of Dot pools.")
    return pools


def load_dot_pool(base: ProfileContext, pool_id: str | None, *, require_sign_in: bool = True) -> PoolConfig | None:
    """Freeze an explicitly consented pool once at startup, independent of caller overrides."""
    if pool_id is None:
        return None
    return _resolve_pool(
        base,
        pool_id,
        _pool_entries(base.codex_home / ".dot_bridge" / "dot-pools.json"),
        require_sign_in=require_sign_in,
    )


def _resolve_pool(
    base: ProfileContext, pool_id: str, pools: list[dict[str, Any]], *, require_sign_in: bool = True
) -> PoolConfig:
    from hashlib import sha256

    folder = base.codex_home / ".dot_bridge"
    ids: set[str] = set()
    selected = None
    for entry in pools:
        if not isinstance(entry, dict) or entry.keys() - {
            "id",
            "members",
            "principals",
            "share_history",
            "probe",
            "member_key",
            "model_routes",
        }:
            raise ValidationError("Invalid Dot pool fields.")
        label = _labels([entry.get("id")])[0]
        if label.casefold() in ids:
            raise ValidationError("Duplicate Dot pool id.")
        ids.add(label.casefold())
        if label == pool_id:
            selected = entry
    if selected is None or selected.get("share_history") is not True:
        raise ProfileIsolationError("An explicit Dot pool and share_history=true consent are required.")
    probe = selected.get("probe", False)
    if not isinstance(probe, bool):
        raise ValidationError("Dot pool probe must be boolean.")
    principals = frozenset(_labels(selected.get("principals")))
    if "loopback-anon" in principals:
        raise ProfileIsolationError("Dot pools require authenticated principals.")
    names = _labels(selected.get("members"))
    if any(name.casefold() in ids for name in names):
        raise ProfileIsolationError("Nested Dot pools are not allowed.")
    mode = selected.get("member_key", "account")
    if mode not in ("account", "workspace_user", "user"):
        raise ValidationError("Expected member_key account, workspace_user or user.")
    root = folder / "pools" / sha256(pool_id.encode()).hexdigest()
    members = _pool_members(base, names, root, by_user=mode != "account", require_sign_in=require_sign_in)
    if mode == "workspace_user" and len({m.workspace for m in members}) != 1:
        raise ProfileIsolationError("Workspace-user pools require a single workspace.")
    homes = [m.profile.codex_home for m in members]
    if len(set(homes)) != len(homes) or len({m.account for m in members}) != len(members):
        raise ProfileIsolationError("Dot pool members must have distinct homes and accounts.")
    identities = [(m.profile.name, os.path.normcase(str(m.profile.codex_home)), m.account) for m in members]
    from .agent_spec import WORKER_UNSUPPORTED_EFFORTS
    from .asb import known_efforts
    from .model_health import valid_model

    routes = {}
    rules = selected.get("model_routes", {})
    if not isinstance(rules, dict):
        raise ValidationError("Expected a model_routes object in the pool.")
    for name, rule in rules.items():
        if not valid_model(name) or not isinstance(rule, dict) or set(rule) != {"first_choice", "instead"}:
            raise ValidationError("Each model route needs first_choice and instead.")
        first, other = rule["first_choice"], rule["instead"]
        if (
            first not in names
            or not isinstance(other, dict)
            or set(other) != {"model", "effort"}
            or not valid_model(other["model"])
            or other["model"] == name
            or not isinstance(other["effort"], str)
            or other["effort"] not in known_efforts() - WORKER_UNSUPPORTED_EFFORTS.keys()
        ):
            raise ValidationError("Choose a pool member and a distinct substitute model with its effort.")
        routes[name] = ModelRoute(members[names.index(first)].profile.name, other["model"], other["effort"])
    revision_fields = [pool_id, identities, sorted(principals), probe]
    if routes:
        revision_fields.append(sorted((k, r.first_choice, r.model, r.effort) for k, r in routes.items()))
    revision = sha256(json.dumps(revision_fields).encode()).hexdigest()
    return PoolConfig(
        pool_id,
        revision,
        members,
        principals,
        probe,
        root,
        tuple(names),
        routes,
    )


def foreground_pool(base, members, principal):
    """Save the standalone grant so a restart and replay status find the same routes."""
    from hashlib import sha256

    from .profile_locks import FileLock
    from .analytics import _ensure_private_dir
    from .fileio import atomic_write_text

    if len(_labels(members)) < 2:
        raise ValidationError("Specify at least two Dot pool profiles.")
    name = "serve-" + sha256(json.dumps([members, principal]).encode()).hexdigest()[:24]
    folder = base.codex_home / ".dot_bridge"
    path = folder / "dot-pools.json"
    try:
        accounts = {_pool_member(base, member).account for member in members}
    except _MemberSignedOut:
        # An earlier start saved how this pool tells its members apart.
        pools = _pool_entries(path, creating=True)
        if not any(isinstance(p, dict) and p.get("id") == name for p in pools):
            raise
        return _resolve_pool(base, name, pools)
    # Some members can share a workspace while others have their own. Then only workspace and user name a seat.
    mode = "workspace_user" if len(accounts) == 1 else "account" if len(accounts) == len(members) else "user"
    entry = dict(id=name, members=members, member_key=mode, principals=[principal], share_history=True)
    _ensure_private_dir(folder)
    with FileLock(str(folder / "gateway.lock"), timeout=30):
        pools = _pool_entries(path, creating=True)
        if entry in pools:
            return _resolve_pool(base, name, pools)
        config = _resolve_pool(base, name, [*pools, entry])
        if any(name.casefold() in {m.casefold() for m in _labels(p.get("members"))} for p in pools):
            raise ValidationError("Pool name conflicts with an existing member.")
        atomic_write_text(path, json.dumps([*pools, entry], indent=2) + "\n", private=True)
        return config


def create_pool(base: ProfileContext, name: str, members: list[str], *, same_workspace: bool, share_history: bool):
    from .profile_locks import FileLock

    from .analytics import _ensure_private_dir
    from .fileio import atomic_write_text

    if not same_workspace or not share_history:
        raise ValidationError(f"Pool creation requires --same-workspace and --share-history. {POOL_CONSENT}")
    validate_pool_name(name)
    if len(_labels(members)) < 2:
        raise ValidationError("Specify at least two Dot pool members.")
    root = base.codex_home / ".dot_bridge"
    _ensure_private_dir(root)
    path = root / "dot-pools.json"
    with FileLock(str(root / "gateway.lock"), timeout=30):
        pools = _pool_entries(path, creating=True)
        pools.append(
            dict(
                id=name,
                members=members,
                principals=[MANAGED_PRINCIPAL],
                member_key="workspace_user",
                share_history=True,
            )
        )
        _resolve_pool(base, name, pools)
        # A new pool name must not turn a pre-existing member into a nested pool.
        if any(name.casefold() in {m.casefold() for m in _labels(p.get("members"))} for p in pools[:-1]):
            raise ValidationError("Pool name conflicts with an existing Dot pool member.")
        atomic_write_text(path, json.dumps(pools, indent=2) + "\n", private=True)
    return {"pool": name, "members": members, "consent": POOL_CONSENT}


def list_pools(base):
    from .gateway import _saved_settings

    root = base.codex_home / ".dot_bridge"
    entries = _pool_entries(root / "dot-pools.json", creating=True)
    selected = (_saved_settings(base.codex_home).get("dot_pool") or "").casefold() if entries else ""
    pools = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValidationError("Expected a saved gateway pool.")
        name = entry.get("id")
        validate_pool_name(name)
        pools.append(
            dict(name=name, member_count=len(_labels(entry.get("members"))), selected=name.casefold() == selected)
        )
    return dict(pools=pools, count=len(pools))


def remove_pool(base, name):
    """Remove only the named local pool definition."""
    from .profile_locks import FileLock

    from .fileio import atomic_write_text
    from .gateway import _saved_settings

    validate_pool_name(name)
    root = base.codex_home / ".dot_bridge"
    path = root / "dot-pools.json"
    if not path.is_file():
        raise ValidationError("Unknown gateway pool.")
    with FileLock(str(root / "gateway.lock"), timeout=30):
        if (_saved_settings(base.codex_home).get("dot_pool") or "").casefold() == name.casefold():
            raise ValidationError("First run dot_bridge gateway configure --no-dot-pool.")
        pools = _pool_entries(path)
        kept = [p for p in pools if p["id"].casefold() != name.casefold()]
        if len(kept) == len(pools):
            raise ValidationError("Unknown gateway pool.")
        atomic_write_text(path, json.dumps(kept, indent=2) + "\n", private=True)
    return dict(pool=name, status="removed")


def selected_profiles(ctx: ProfileContext, names: str) -> dict[str, ProfileContext]:
    """Resolve the stdio allowlist from discovery metadata. Homes can be offline."""
    index = _index_profiles(ctx.discovered)
    selected = {}
    homes = set()
    for item in names.split(","):
        name = item.strip()
        profile = index.get(name.casefold())
        if not profile or name.casefold() == "auto":
            raise ValidationError(f"Expected a configured profile name in --profiles, got {name!r}.")
        home = profile.codex_home.resolve()
        if home in homes:
            raise ValidationError("Each --profiles entry must have a distinct Codex home.")
        homes.add(home)
        selected[name] = ProfileContext(
            name, home, "mcp --profiles", locked_codex_home=home, config_path=ctx.config_path
        )
    return selected
