# SPDX-License-Identifier: 0BSD
"""One-shot and managed Claude Code settings for a single loopback Dot profile."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
from dataclasses import asdict
from pathlib import Path

from .windows_console import terminal_options
from .fileio import read_shared_bytes
from . import gateway, hosts
from .agent_spec import DEFAULT_MODEL
from .desktop import backend_state
from .errors import ValidationError
from .install_mcp import launcher_command
from .registry import process, registered_path

PRICE_NOTE = (
    "Claude shows list prices. Run dot_bridge usage --source bridge --wire messages --by session for bridge estimates."
)
MISSING_BACKUP = "This profile lacks the Claude backup. Retry dot_bridge use claude --status with the original home."
MODEL_ENV = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
)


def add_arguments(launch, use):
    for parser in (launch, use):
        parser.add_argument("--model", help="Dot model or configured alias. Defaults to the profile model.")
        parser.add_argument("--haiku-model", help="Opt in to a separate Haiku target at low effort.")
        parser.add_argument(
            "--isolated-config", dest="claude_config_dir", type=Path, help="Claude Code configuration directory."
        )
    launch.add_argument("--dry-run", action="store_true", help="Preview the gateway and model settings.")
    launch.add_argument("--key-helper", metavar="ORIGIN", help=argparse.SUPPRESS)
    launch.add_argument("claude_args", nargs=argparse.REMAINDER, help="Pass Claude Code arguments after --.")
    mode = use.add_mutually_exclusive_group()
    mode.add_argument("--status", action="store_true", help="Check managed Claude settings.")
    mode.add_argument("--rollback", action="store_true", help="Restore the previous Claude settings.")
    use.add_argument("--scope", choices=("user", "project", "local"), default="user", help="Claude settings scope.")
    use.epilog = (
        "For Claude setup conflicts, check the shell and Claude settings. "
        "Common conflicts include ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, CLAUDE_CODE_OAUTH_TOKEN, "
        "CLAUDE_CODE_USE_VERTEX, CLAUDE_CODE_USE_BEDROCK and CLAUDE_CODE_USE_FOUNDRY. "
        "Clear conflicting settings before retrying dot_bridge use claude --dry-run."
    )


def _origin(home):
    state = backend_state(home)
    base = state.get("base_url") or ""
    match = re.fullmatch(r"http://127\.0\.0\.1:(\d+)/v1", base)
    if state["backend"] != "dots" or not match or not gateway._wired(home, int(match[1])):
        raise ValidationError("Claude needs a managed Dot provider. Run dot_bridge use dots for this profile.")
    settings = gateway._saved_settings(home)
    gateway.require_dot_settings(settings)
    root = home / ".dot_bridge"
    if gateway._active(root):
        record = gateway._read_record(root / "managed.json")
        gateway.require_dot_settings(record)
        gateway.require_dot_settings(record["settings"])
        if record["port"] != int(match[1]):
            raise ValidationError("Claude and the running gateway use different ports. Run dot_bridge gateway status.")
    if settings.get("port", int(match[1])) != int(match[1]):
        raise ValidationError("Gateway ports differ. Run dot_bridge use dots --port " + match[1])
    return base.removesuffix("/v1"), state.get("model") or DEFAULT_MODEL


def _start(home, origin):
    # Same serialized startup and rotation as Codex. Check the exact listener
    # before handing anything to the helper's stdout.
    result = gateway.manage(home, "token", environ={})
    if not gateway.verified_gateway(home, origin + "/v1", dot_only=True):
        raise ValidationError("Cannot verify the Dot listener. Run dot_bridge gateway status.")
    return result


def _command(home, origin):
    argv = [launcher_command(), "--codex-home", str(home.resolve()), "claude", "--key-helper", origin]
    if os.name == "nt":
        if any(re.search(r'["%!\r\n]', part) for part in argv):
            raise ValidationError("Unsafe Windows helper path. Retry with a simple launcher and profile path.")
        return " ".join('"' + part + '"' for part in argv)
    return shlex.join(argv)


def _profile_families(home):
    from .catalog import base_rows, cached_models, local_catalog_path, read_local_catalog
    from .model_aliases import managed_families, recommended_aliases

    if families := managed_families(home):
        return families
    rows = base_rows(cached_models(home)) or base_rows(read_local_catalog(local_catalog_path(home)) or [])
    return recommended_aliases(rows, default=_origin(home)[1].split("@", 1)[0])


def _plan(home, model, haiku, *, families=None):
    origin, default = _origin(home)
    model = model or default
    hosts.checked_model(home, model, None)
    env = hosts.claude_env(origin, api_key=None, model=model)
    if families:
        from .model_aliases import family_aliases, profile_aliases, resolve_model

        configured = profile_aliases(home)
        aliases = family_aliases(configured, families)
        for family in ("sonnet", "opus", "haiku"):
            if family == "haiku" and haiku:
                continue
            label = "claude-" + family
            target, effort, _, matched = resolve_model(aliases, label, None, None)
            if not matched:
                continue
            value = (
                label if resolve_model(configured, label, None, None)[3] else target + (f"@{effort}" if effort else "")
            )
            hosts.checked_model(home, value, effort)
            env[f"ANTHROPIC_DEFAULT_{family.upper()}_MODEL"] = value
    if haiku:
        if "@" in haiku:
            raise ValidationError("Haiku uses low effort. Pass --haiku-model without a suffix.")
        hosts.checked_model(home, haiku + "@low", "low")
        env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = haiku + "@low"
    return {"env": env, "apiKeyHelper": _command(home, origin)}


def _competing(key):
    return key.upper().startswith(
        (
            "ANTHROPIC_",
            "CLAUDE_CODE_OAUTH_",
            "CLAUDE_CODE_USE_",
            "CLAUDE_CODE_API_KEY_",
            "CLAUDE_CODE_SUBAGENT_MODEL",
            "DOT_BRIDGE_HTTP_TOKEN",
        )
    )


def launch(home, args):
    if args.key_helper:
        origin, _ = _origin(home)
        if args.key_helper != origin or args.claude_args or args.dry_run:
            raise ValidationError("Claude helper origin changed. Run dot_bridge use claude --status.")
        if process.get("ANTHROPIC_BASE_URL", origin) != origin:
            raise ValidationError("Claude selected another endpoint. Check dot_bridge use claude --status.")
        proof = inspect_providers(home, [], False)
        if not proof["ok"]:
            raise ValidationError(proof["error"])
        print(_start(home, origin)["token"], flush=True)
        return 0
    plan = _plan(home, args.model, args.haiku_model)
    if args.dry_run:
        print(json.dumps(dict(settings=plan, note=PRICE_NOTE)))
        return 0
    candidate = hosts.claude_candidate()
    if not candidate or (os.name == "nt" and candidate[0].suffix.lower() != ".exe"):
        raise ValidationError("Claude Code executable missing. Install the native CLI and retry dot_bridge claude.")
    argv = args.claude_args
    if argv and argv[0] != "--":
        raise ValidationError("Claude arguments need a separator. Run dot_bridge claude -- ARGS.")
    if any(arg.split("=", 1)[0] in {"--settings", "--setting-sources"} for arg in argv[1:]):
        raise ValidationError(
            "Claude settings would override the helper. Retry dot_bridge claude without settings flags."
        )
    env = {k: v for k, v in process.items() if not _competing(k)}
    if args.claude_config_dir:
        env["CLAUDE_CONFIG_DIR"] = str(args.claude_config_dir.expanduser().resolve())
    env.update(plan["env"])
    _start(home, env["ANTHROPIC_BASE_URL"])
    command = [str(candidate[0]), "--setting-sources", "", "--settings", json.dumps(plan), *argv[1:]]
    try:
        return subprocess.run(command, env=env, check=False, **terminal_options()).returncode
    except OSError as exc:
        raise ValidationError("Cannot launch Claude Code. Check claude --version and retry dot_bridge claude.") from exc


def settings_path(directory=None, scope="user"):
    if scope == "user":
        root = Path(directory or process.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser().resolve()
    else:
        if directory:
            raise ValidationError("Project settings use the working directory. Retry without --isolated-config.")
        root = Path.cwd() / ".claude"
    return root / ("settings.local.json" if scope == "local" else "settings.json")


def _record(home, path):
    name = hashlib.sha256(os.path.normcase(str(path)).encode()).hexdigest()
    return registered_path(home, "D/claude-settings-{digest}.json", digest=name)


def _preset_view(plan, families, haiku):
    if not families:
        return {}
    env = plan["env"]
    view = {"claude_aliases": "recommended"}
    if env["ANTHROPIC_MODEL"] != env["ANTHROPIC_DEFAULT_SONNET_MODEL"]:
        view["scope_model"] = env["ANTHROPIC_MODEL"]
        view["profile_sonnet"] = env["ANTHROPIC_DEFAULT_SONNET_MODEL"]
    if haiku:
        view["scope_haiku"] = env["ANTHROPIC_DEFAULT_HAIKU_MODEL"]
    return view


def _original(record):
    try:
        raw = record["original"]
        doc = {} if raw is None else json.loads(raw.lstrip("\ufeff"))
        if not isinstance(doc, dict) or not isinstance(doc.get("env", {}), dict) or "apiKeyHelper" in doc:
            raise ValueError
        return doc
    except (KeyError, ValueError, AttributeError, TypeError) as exc:
        raise ValidationError(
            "The Claude backup is invalid. Recover the original backup before running dot_bridge use claude --rollback."
        ) from exc


def _owned(doc, plan):
    if (
        not isinstance(plan, dict)
        or not isinstance(plan.get("env"), dict)
        or not isinstance(plan.get("apiKeyHelper"), str)
        or set(plan["env"]) != set(MODEL_ENV)
    ):
        return False
    return doc.get("apiKeyHelper") == plan["apiKeyHelper"] and all(
        doc.get("env", {}).get(k) == v for k, v in plan["env"].items()
    )


def _check_conflicts(doc):
    inherited = process.copy()
    for key in (*MODEL_ENV, "CLAUDE_CODE_SUBAGENT_MODEL"):
        if inherited.get(key) and inherited[key] != doc.get("env", {}).get(key):
            raise ValidationError(f"{key} overrides Claude settings. Clear it and retry dot_bridge use claude.")
    for env in (inherited, doc.get("env", {})):
        if any(
            _competing(k) and ("KEY" in k.upper() or "TOKEN" in k.upper() or "USE_" in k.upper()) and env[k]
            for k in env
        ):
            raise ValidationError(
                "Claude credentials or provider variables conflict. Clear them and retry dot_bridge use claude."
            )


def _check_scopes(path, plan):
    project, local = settings_path(scope="project"), settings_path(scope="local")
    user = settings_path() if path in (project, local) else path
    for other in {user, project, local} - {path}:
        doc = hosts._config(other)
        env = doc.get("env", {})
        if not isinstance(env, dict) or ("apiKeyHelper" in doc and doc["apiKeyHelper"] != plan["apiKeyHelper"]):
            raise ValidationError(
                "Claude scopes conflict. Check the other settings files before dot_bridge use claude."
            )
        if any(_competing(k) and (k in MODEL_ENV or v) and v != plan["env"].get(k) for k, v in env.items()):
            raise ValidationError(
                "Another Claude scope overrides provider settings. Clear it before dot_bridge use claude."
            )


def _identity(raw):
    return None if raw is None else hashlib.sha256(raw.encode("utf8")).hexdigest()


def _save_backup(record, data):
    if data is None:
        record.unlink(missing_ok=True)
    else:
        hosts._atomic_write_text(record, json.dumps(data), mode=0o600)


def _recover(record, saved, raw, dry_run):
    if not saved:
        return saved
    _original(saved)
    if "phase" not in saved:
        # Pre-journal interruption before installation or after exact restoration.
        if raw == saved["original"]:
            if not dry_run:
                record.unlink()
            return None
        return saved
    if saved["phase"] not in ("install", "restore") or not {"before", "after", "previous"} <= saved.keys():
        raise ValidationError("Invalid Claude journal. Recover the backup before dot_bridge use claude --rollback.")
    current = _identity(raw)
    if current == saved["after"]:
        result = (
            None
            if saved["phase"] == "restore"
            else {k: v for k, v in saved.items() if k not in ("phase", "before", "after", "previous")}
        )
    elif current == saved["before"]:
        result = saved["previous"]
    else:
        raise ValidationError(
            "Claude settings changed during setup. Recover the last known file before dot_bridge use claude."
        )
    if not dry_run:
        _save_backup(record, result)
    return result


def _commit(path, record, raw, updated, old, new):
    pending = dict(
        new or old,
        phase="restore" if new is None else "install",
        before=_identity(raw),
        after=_identity(updated),
        previous=old,
    )
    _save_backup(record, pending)
    if updated is None:
        path.unlink()
    else:
        hosts._atomic_write_text(path, updated)
    _save_backup(record, new)


def inspect_settings(home, path):
    from .errors import BridgeError

    record = _record(home, path)
    try:
        doc = hosts._config(path)
        if not record.exists():
            if "--key-helper" in str(doc.get("apiKeyHelper", "")):
                return dict(ok=False, status="missing_backup", error=MISSING_BACKUP)
            return dict(ok=True, status="unmanaged")
        saved = hosts._config(record)
        _original(saved)
        if "phase" in saved:
            raise ValidationError(
                "Claude setup stopped during a write. Repeat the interrupted dot_bridge use claude command."
            )
        plan = saved["settings"]
        origin, _ = _origin(home)
        _check_conflicts(doc)
        if _owned(doc, plan) and plan["apiKeyHelper"] == _command(home, origin):
            _check_scopes(path, plan)
            env = plan["env"]
            haiku = env["ANTHROPIC_DEFAULT_HAIKU_MODEL"]
            target = haiku.removesuffix("@low") if haiku != env["ANTHROPIC_MODEL"] else None
            families = _profile_families(home) if saved.get("recommended") else None
            if families and not saved.get("haiku_override"):
                target = None
            if plan == _plan(home, env["ANTHROPIC_MODEL"], target, families=families):
                return dict(ok=True, status="managed", settings=plan, **_preset_view(plan, families, target))
    except (KeyError, TypeError, AttributeError, OSError, BridgeError) as exc:
        if isinstance(exc, BridgeError):
            return dict(ok=False, status="conflict", error=str(exc))
    return dict(
        ok=False,
        status="drift",
        error="Claude settings changed. Check the saved settings before running dot_bridge use claude --rollback.",
    )


def inspect_providers(home, directories, all_profiles):
    paths = [settings_path(), settings_path(scope="project"), settings_path(scope="local")]
    for directory in hosts.claude_code_dirs(directories, all_profiles=all_profiles):
        paths.append(settings_path(directory or Path.home() / ".claude"))
    managed = []
    for path in dict.fromkeys(paths):
        result = inspect_settings(home, path)
        if result["status"] != "unmanaged":
            managed.append(dict(path=str(path), **result))
    if not managed:
        return dict(ok=True, status="unmanaged")
    failed = next((row for row in managed if not row["ok"]), None)
    return dict(failed or managed[0], entries=managed)


def setup(home, args):
    from contextlib import nullcontext

    from .profile_locks import FileLock
    from .profile_paths import make_directory

    path = settings_path(args.claude_config_dir, args.scope)
    if args.signed_in or args.port is not None or args.no_max_models:
        raise ValidationError(
            "Codex options do not configure Claude. Retry dot_bridge use claude without Codex options."
        )
    preset = getattr(args, "claude_aliases", None)
    if (args.status or args.rollback) and (args.model or args.haiku_model or preset):
        raise ValidationError("Status and rollback keep the saved model. Retry without model options.")
    if args.status:
        return dict(path=str(path), **inspect_settings(home, path))
    record = _record(home, path)
    if not args.dry_run:
        make_directory(path.parent, parents=True, exist_ok=True)
    with nullcontext() if args.dry_run else FileLock(str(path.resolve()) + ".dot-bridge.lock", timeout=10):
        doc = hosts._config(path)
        if not isinstance(doc.get("env", {}), dict) or path.is_symlink():
            raise ValidationError(
                "Claude needs a regular settings file with an env object. Fix it and retry dot_bridge use claude."
            )
        raw = read_shared_bytes(path).decode("utf8") if path.exists() else None
        old = _recover(record, hosts._config(record) if record.exists() else None, raw, args.dry_run)
        if old is not None:
            before = _original(old)
        if old is not None and not _owned(doc, old.get("settings")):
            raise ValidationError(
                "Managed Claude fields changed. Restore them before dot_bridge use claude --rollback."
            )
        result = dict(ok=True, path=str(path), backup_path=str(record), dry_run=args.dry_run, changed=False)
        if args.rollback:
            if not old:
                if "--key-helper" in str(doc.get("apiKeyHelper", "")):
                    raise ValidationError(MISSING_BACKUP)
                return dict(result, status="unmanaged")
            original = old["original"]
            doc.pop("apiKeyHelper")
            for key in old["settings"]["env"]:
                if key in before.get("env", {}):
                    doc["env"][key] = before["env"][key]
                else:
                    doc["env"].pop(key)
            if not doc["env"] and "env" not in before:
                del doc["env"]
            updated = original if doc == before else json.dumps(doc, indent=2) + "\n"
            if not args.dry_run:
                _commit(path, record, raw, updated, old, None)
            return dict(result, status="preview" if args.dry_run else "restored", changed=True)
        if not old and "apiKeyHelper" in doc:
            raise ValidationError(
                "Another helper owns Claude authentication. Remove it before running dot_bridge use claude."
            )
        families = _profile_families(home) if preset else None
        plan = _plan(home, args.model, args.haiku_model, families=families)
        result.update(_preset_view(plan, families, args.haiku_model))
        _check_conflicts({"env": {**doc.get("env", {}), **plan["env"]}})
        _check_scopes(path, plan)
        new = dict(original=old["original"] if old else raw, settings=plan)
        if families:
            new["recommended"] = {key: asdict(alias) for key, alias in families.items()}
            if args.haiku_model:
                new["haiku_override"] = True
        changed = old != new
        if changed and not args.dry_run:
            doc.setdefault("env", {}).update(plan["env"])
            doc["apiKeyHelper"] = plan["apiKeyHelper"]
            _commit(path, record, raw, json.dumps(doc, indent=2) + "\n", old, new)
        return dict(
            result, status="preview" if args.dry_run else "managed", changed=changed, settings=plan, note=PRICE_NOTE
        )
