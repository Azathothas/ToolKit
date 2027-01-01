# SPDX-License-Identifier: 0BSD
"""Run with the *selected release's* interpreter so repair uses its packaged documents."""

import hashlib
import inspect
import json
import sys
import tomllib
from contextlib import nullcontext
from functools import partial
from pathlib import Path

NOT_LOCAL_LAUNCHER = "not_local_launcher"
NOT_LOCAL = "The dot_bridge MCP entry is not a local launcher."
OTHER_COMMAND = "Another command owns this MCP entry."


def _read(path):
    """A client can replace its own file at this moment. The selected release can be older than this reader."""
    try:
        from dot_bridge.fileio import read_shared_bytes
    except ImportError:
        return path.read_bytes()
    return read_shared_bytes(path)


def other_installation(command, launcher):
    """A surviving absolute bridge launcher owns its client. Missing old launchers can still be repaired."""
    if not isinstance(command, str):
        return False
    path = Path(command)
    return (
        path.is_absolute()
        and path.name.lower().replace("-", "_") in ("dot_bridge", "dot_bridge.exe", "dot_bridge.cmd", "dot_bridge.ps1")
        and path.is_file()
        and path.resolve() != Path(launcher).resolve()
    )


def _claude_binding(config):
    from dot_bridge.errors import ValidationError
    from dot_bridge.hosts import _config
    from dot_bridge.install_mcp import _bridge_arguments

    entry = _config(config).get("mcpServers", {}).get("dot_bridge")
    if entry is None:
        return None
    try:
        args, index = _bridge_arguments(entry)
    except ValidationError as exc:
        # An HTTP entry or another command (for example uvx) is not a launcher update manages.
        # Skip it without counting an error, because no repair command can change it (rev-h10 R1).
        if str(exc).startswith((NOT_LOCAL, OTHER_COMMAND)):
            return NOT_LOCAL_LAUNCHER
        raise
    if index < 2 or args[0] != "--codex-home" or not Path(args[1]).is_absolute():
        raise ValueError("Expected an absolute --codex-home in the managed entry.")
    if any(a.split("=")[0] == "--codex-home" for a in args[2:]):
        raise ValueError("Ambiguous --codex-home in the managed entry.")
    return Path(args[1]).resolve(), args, entry.get("command")


def _discover_claude(homes, launcher, out, *, skip_other=True, options=()):
    from dot_bridge.errors import ValidationError
    from dot_bridge.hosts import claude_code_dirs, claude_path
    from dot_bridge.updater import command_line

    default = (Path.home() / ".claude").resolve()
    registered = {}
    owners = set()
    profiles = []
    managed = {Path(h).resolve() for h in homes}
    for home in managed:
        for record in (home / ".dot_bridge/claude-profiles").glob("*.json"):
            try:
                value = json.loads(_read(record))
                if not isinstance(value, str) or not Path(value).is_absolute():
                    raise ValueError("Expected an absolute Claude profile path.")
                if Path(value) != Path(value).resolve():
                    raise ValueError("Recorded Claude profile path changed or is linked.")
                registered[Path(value)] = home
            except (OSError, ValueError, RuntimeError) as exc:
                repair = command_line([launcher, "--codex-home", home, "update", *options])
                out[str(record)] = dict(error=str(exc), repair=repair)
    seen = set()
    for directory in claude_code_dirs(registered, all_profiles=True):
        root = directory or default
        try:
            if root.absolute() != root.resolve() and root.resolve() not in registered:
                continue
            root = root.resolve()
            if root in seen:
                continue
            seen.add(root)
            config = claude_path("claude-code", root)
            binding = _claude_binding(config)
            if binding == NOT_LOCAL_LAUNCHER:
                out[str(root)] = dict(target="claude-code", config_path=str(config), skipped=NOT_LOCAL_LAUNCHER)
                continue
            if binding is None:
                if root in registered:
                    # A deleted registration can outlive the directory it identified.
                    # Require a surviving skill receipt before treating an entryless root as an owner.
                    receipt = root / ".dot_bridge/docs.json"
                    if receipt.is_file() and receipt.resolve() == receipt:
                        state = json.loads(_read(receipt))
                        if isinstance(state, dict) and any(k.startswith("skills/") for k in state):
                            owners.add(root)
                continue
            home, args, command = binding
            if skip_other and other_installation(command, launcher):
                out[str(root)] = dict(
                    target="claude-code", config_path=str(config), skipped="other_installation", launcher=command
                )
                continue
            if home not in managed:
                out[str(root)] = dict(
                    target="claude-code", config_path=str(config), codex_home=str(home), skipped="other_codex_home"
                )
                continue
            shared = (root / "skills").resolve()
            profiles.append((root, home, args, config, shared))
            owners.add(root)
        except (ValidationError, ValueError, OSError, RuntimeError) as exc:
            # Parsing failed before ownership could be established. Retry discovery
            # after the JSON is fixed, without proposing a new MCP installation.
            retry = [launcher, "--codex-home", homes[0], "update"] if homes else [launcher, "update"]
            out[str(root)] = dict(target="claude-code", error=str(exc), repair=command_line([*retry, *options]))
    profiles.sort(key=lambda p: (p[4] != p[0] / "skills", p[0] != default, str(p[0])))
    return profiles, owners


def _profile_error(root, home, launcher, exc):
    from dot_bridge.updater import command_line

    argv = [launcher]
    if home is not None:
        argv.extend(["--codex-home", home])
    argv.extend(["install-mcp", "--target", "claude-code", "--scope", "user", "--claude-config-dir", root])
    return dict(target="claude-code", error=str(exc), repair=command_line(argv))


def claude_profiles(homes):
    profiles, _ = _discover_claude(homes, "dot_bridge", {}, skip_other=False)
    for root, home, args, config, _ in profiles:
        yield root, home, args, config


class UnattendedSkillEdit(ValueError):
    def __init__(self, folder):
        super().__init__(
            f"Review modified skills in {folder} before updating. Without --unattended the update keeps your edits, "
            "or backs them up and replaces them if you add --force."
        )


def verify_documents(rows, checked, assets=None):
    for key, row in rows.items():
        if row["status"] == "imported" and assets is not None:
            check = checked[key]
            source = Path(check["imported_from"])
            if assets[key] not in source.read_text(encoding="utf-8-sig"):
                raise ValueError(f"Hash verification failed for imported guidance in {source}")
            row["verified_sha256"] = check["expected"]
        elif row["action"] not in ("none", "uninstall") or row["status"] == "current":
            check = checked[key]
            if check["actual"] != check["expected"] or check["status"] != "current":
                raise ValueError(f"Hash verification failed for {row['path']}")
            row["verified_sha256"] = check["actual"]


def uses_earlier_skill_name(documents):
    # The released cloud skill writer cannot update the compute skill that stays on disk.
    return "skills/dot-bridge-cloud/SKILL.md" in documents and "skills/dot-bridge-compute/SKILL.md" not in documents


def repair(homes, launcher, apply, force, unattended, documents=None, to=None):
    from dot_bridge import install_mcp
    from dot_bridge.documentation import reconcile as reconcile_documents, refresh
    from dot_bridge.install_mcp import config_lock, update_codex_config

    # Older pinned releases also build provider auth entries from their public command.
    install_mcp.installed_command = lambda: Path(launcher)
    out = {}
    for name in homes:
        home = Path(name)
        with config_lock(home) if apply else nullcontext():
            config = home / "config.toml"
            if config.is_file():
                data = tomllib.loads(config.read_text(encoding="utf-8-sig"))
                servers = data.get("mcp_servers", {})
                entry = servers.get("dot_bridge") if isinstance(servers, dict) else None
                command = entry.get("command") if isinstance(entry, dict) else None
                if other_installation(command, launcher):
                    out[name] = dict(config_path=str(config), skipped="other_installation", launcher=command)
                    continue
            if documents is None:
                rows = refresh(home, preview=True, force=force)
            else:
                from dot_bridge.documentation import LEGACY, LEGACY_HINT, reconcile

                rows = reconcile(home, documents, LEGACY, LEGACY_HINT, preview=True, force=force)
            if unattended and any(r["status"] == "modified" and k.startswith("skills/") for k, r in rows.items()):
                raise UnattendedSkillEdit(home)
            mcp = update_codex_config(home, command=launcher, bootstrap=True, dry_run=not apply)
            if apply:
                options = {}
                if (
                    uses_earlier_skill_name(rows)
                    and "preserve_other_receipts" in inspect.signature(reconcile_documents).parameters
                ):
                    options["preserve_other_receipts"] = True
                rows = refresh(home, force=force, **options)
                checked = refresh(home, inspect_only=True)
                verify_documents(rows, checked)
                if update_codex_config(home, command=launcher, bootstrap=True, dry_run=True)["changed"]:
                    raise ValueError(f"MCP verification failed for {home}")
            config = Path(mcp["config_path"])
            out[name] = {
                "documents": rows,
                "mcp": mcp["status"],
                **{k: mcp[k] for k in ("provider_advice", "other_entries", "gateway_task") if mcp.get(k)},
                "config_path": str(config),
                "config_sha256": hashlib.sha256(_read(config)).hexdigest() if apply else None,
            }
    from dot_bridge.errors import ValidationError

    # A repair command that forgets the tag would leave the chosen release.
    options = [*(["--to", to] if to else []), *(["--unattended"] if unattended else [])]
    profiles, owners = _discover_claude(homes, launcher, out, options=options)
    skill_plans = {}
    for root, home, _, config, shared in profiles:
        try:
            out[str(root)] = _repair_claude(
                root, home, config, shared, launcher, apply, force, unattended, documents, owners, skill_plans, out
            )
        except UnattendedSkillEdit:
            # This is the explicit policy for unattended upgrades.
            raise
        except (ValidationError, ValueError, OSError, RuntimeError) as exc:
            out[str(root)] = _profile_error(root, home, launcher, exc)
    _other_entries(homes, launcher, apply, out)
    return out


def _other_entries(homes, launcher, apply, out):
    """Entries of any name and home that start this launcher, in each client file that no step above has written."""
    try:
        from dot_bridge.client_entries import repair_known
    except ImportError:
        return  # The selected release is older and reads its own names.
    rows = {row["config_path"]: row for row in out.values() if row.get("config_path")}
    done = [path for path, row in rows.items() if "mcp" in row]
    for path, entries in repair_known(homes, launcher, apply=apply, skip=done).items():
        if path in rows:
            entries = [entry for entry in entries if entry["name"]]  # Its own row has the error of the file.
            if entries:
                rows[path]["other_entries"] = entries
        elif any(entry["name"] for entry in entries):
            out[path] = dict(config_path=path, other_entries=entries)


def _repair_claude(root, home, config, shared, launcher, apply, force, unattended, documents, owners, skill_plans, out):
    from dot_bridge import documentation
    from dot_bridge.hosts import install_claude
    from dot_bridge.profiles import ProfileContext

    assets = (
        documentation.bundle("claude-code")
        if documents is None
        else {"CLAUDE.md" if k == "AGENTS.md" else k: v for k, v in documents.items()}
    )
    linked = shared != root / "skills"
    skills = {k: v for k, v in assets.items() if k.startswith("skills/")}
    owner = shared.parent
    allowed = linked and shared.name == "skills" and owner in owners and "error" not in out.get(str(owner), {})
    blocked = {}
    for key in skills:
        if linked and not allowed:
            break
        path = root / key
        inside = shared / Path(key).relative_to("skills")
        if path.resolve() != inside:
            blocked[key] = dict(
                path=str(path),
                status="shared",
                shared=True,
                action="none",
                shared_source=str(path.resolve()),
                problem=f"Unmanaged skill target: {path.resolve()}",
            )
    local = {k: v for k, v in assets.items() if k not in blocked and not (linked and k in skills)}
    reconcile_docs = documentation.reconcile
    if "keep_removed_claude_hint" not in inspect.signature(reconcile_docs).parameters:
        # Rollback uses the selected release's assets and the driver's receipt-preserving writer.
        from importlib.util import module_from_spec, spec_from_file_location

        spec = spec_from_file_location("dot_bridge._update_docs", Path(__file__).with_name("documentation.py"))
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        reconcile_docs = module.reconcile
    reconcile = partial(
        reconcile_docs, root, local, documentation.LEGACY, documentation.LEGACY_HINT, keep_removed_claude_hint=True
    )
    options = {"preserve_other_receipts": True} if linked or blocked or uses_earlier_skill_name(assets) else {}
    rows = reconcile(preview=True, force=force)
    for key, row in rows.items():
        if row["status"] == "imported":
            source = Path(row["imported_from"])
            inspected = documentation.reconcile(
                source.parent,
                {source.name: assets[key]},
                documentation.LEGACY,
                documentation.LEGACY_HINT,
                inspect_only=True,
            )[source.name]
            planned = out.get(str(source.parent), {}).get("documents", {}).get(source.name, {})
            if inspected["status"] != "current" and (apply or planned.get("action", "none") == "none"):
                problem = (
                    f"Imported guidance is {inspected['status']} at {source}. Review and refresh its managed block."
                )
                row["problem"] = problem
                # The importing profile never writes the imported block, so repair its source (rev-h10 R1).
                from dot_bridge.updater import command_line

                fix = [launcher, "--codex-home", home, "install-skill", "--target", "claude-code"]
                fix += ["--claude-config-dir", source.parent] + (
                    ["--force"] if inspected["status"] == "modified" else []
                )
                return dict(target="claude-code", error=problem, repair=command_line(fix), documents=rows)
    owner_docs = None
    if allowed and shared not in skill_plans:
        owner_skills = {k: v for k, v in skills.items() if k not in blocked}
        owner_docs = partial(reconcile_docs, owner, owner_skills, documentation.LEGACY, documentation.LEGACY_HINT)
        owner_rows = owner_docs(preview=True, force=force)
    else:
        owner_rows = skill_plans.get(shared, {})
    if unattended and any(r["status"] == "modified" for k, r in (owner_rows or rows).items() if k in skills):
        raise UnattendedSkillEdit(owner if allowed else root)

    ctx = ProfileContext(home.name, home, "update")
    params = (ctx, "claude-code", root, "user", None, False)
    if "existing_only" in inspect.signature(install_claude).parameters:
        install = partial(install_claude, *params, existing_only=True, command=str(launcher))
    else:
        install = partial(_legacy_entry, config, home, launcher)

    mcp = install(True)
    if apply:
        if (root / "skills").resolve() != shared:
            raise ValueError("Shared skills target changed during repair.")
        if owner_docs:
            owner_rows = owner_docs(force=force, preserve_other_receipts=True)
            verify_documents(owner_rows, owner_docs(inspect_only=True))
        mcp = install(False)
        rows = reconcile(force=force, **options)
        verify_documents(rows, reconcile(inspect_only=True), assets)
        if install(True)["changed"]:
            raise ValueError(f"MCP verification failed for {root}")
    if apply and (root / "skills").resolve() != shared:
        raise ValueError("Shared skills target changed during verification.")
    if linked:
        if apply and allowed:
            verify = {k: v for k, v in skills.items() if k not in blocked and owner_rows[k].get("verified_sha256")}
            if any((root / k).resolve() != owner / k for k in verify):
                raise ValueError(f"Shared skill target changed during verification in {root}")
            checked = reconcile_docs(owner, verify, documentation.LEGACY, documentation.LEGACY_HINT, inspect_only=True)
            for key, row in checked.items():
                if row["status"] != "current" or row["actual"] != owner_rows[key]["verified_sha256"]:
                    raise ValueError(f"Shared skill verification failed for {root / key}")
        if owner_docs:
            skill_plans[shared] = owner_rows
        for key in skills:
            if key in blocked:
                continue
            if allowed:
                row = dict(owner_rows[key], shared_source_action=owner_rows[key]["action"])
            else:
                row = dict(status="shared", problem=f"Unmanaged shared skills target: {shared}")
            rows[key] = dict(row, path=str(root / key), shared_source=str(shared), action="none", shared=True)
    else:
        skill_plans[shared] = rows
    rows.update(blocked)
    return dict(
        target="claude-code",
        documents=rows,
        mcp_changed=mcp["changed"],
        mcp=("updated" if apply else "would update") if mcp["changed"] else "no change",
        config_path=str(config),
        codex_home=str(home),
        **({"other_entries": mcp["other_entries"]} if mcp.get("other_entries") else {}),
        config_sha256=hashlib.sha256(_read(config)).hexdigest() if apply else None,
    )


def _legacy_entry(config, home, launcher, preview):
    from .profile_locks import FileLock

    from dot_bridge.fileio import atomic_write_text
    from dot_bridge.hosts import _backup_file, _config

    with nullcontext() if preview else FileLock(str(config) + ".bridge.lock", timeout=10):
        raw = _read(config)
        binding = _claude_binding(config)
        if not binding or binding[0] != home:
            raise ValueError(f"Changed Claude entry in {config}")
        doc = _config(config)
        current = doc["mcpServers"]["dot_bridge"]
        entry = dict(current, command=str(launcher), args=binding[1])
        changed = entry != current
        if changed and not preview:

            def check_original():
                if _read(config) != raw:
                    raise ValueError(f"Claude configuration changed during repair: {config}")

            check_original()
            _backup_file(config)
            doc["mcpServers"]["dot_bridge"] = entry
            atomic_write_text(
                config, json.dumps(doc, ensure_ascii=False, indent=2) + "\n", before_replace=check_original
            )
        return {"changed": changed}


if __name__ == "__main__":
    from filelock import Timeout

    try:
        print(json.dumps(repair(**json.load(sys.stdin))))
    except Timeout as exc:
        try:
            from dot_bridge.lock_holder import refusal
        except ImportError:  # The selected release is older.
            raise exc from None
        raise SystemExit(refusal(exc.lock_file)) from None
