# SPDX-License-Identifier: 0BSD
"""Local CLI setup and an optional upgrade of an existing cloud worker configuration."""

import hashlib
import http.client
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import NamedTuple

from filelock import Timeout

from .windows_console import BACKGROUND
from .profile_locks import FileLock
from .profile_paths import make_directory
from .errors import AuthError, ValidationError
from .fileio import atomic_replace
from .install_mcp import config_lock, update_codex_config
from .runtime_env import MIN_CODEX_CLI_VERSION, binary_stamp, codex_binary_version, private_codex, resolve_codex

CODEX = MIN_CODEX_CLI_VERSION
SETUP_FAILED = 5
INCOMPLETE_DETACH = 6
CODEX_DOWNLOAD_FAILED = 15
# A required setup decision was previewed or has no interactive input.
NEEDS_CONFIRMATION = 11
PINNED_SHA256: dict[str, str] = {}
PINNED_SHA256["x86_64-unknown-linux-musl"] = "ce7f935d57c42f85e579062da33705e99bd1f88dd174d2abd866db077e63d22c"
PINNED_SHA256["aarch64-unknown-linux-musl"] = "191243322a421a9d6004051abae7258438566b726ac748d91a10c6aaf01bfeff"
PINNED_SHA256["x86_64-apple-darwin"] = "9e1e400b020b294c79b3b4ea9a29a7c55a87c7ad6a8d242cbda2ecb9a51a139d"
PINNED_SHA256["aarch64-apple-darwin"] = "3e43ec65bf306ff632639c68dda3be8569abae488898e5ac32fd33ddaf0338f1"
PINNED_SHA256["x86_64-pc-windows-msvc"] = "a7e945068d6eee4c2f6ffbaf0e7532fb1f2fbee787f87c967c0303d81a19b03b"
PINNED_SHA256["aarch64-pc-windows-msvc"] = "c47721f18544b3b6c55f1a8da2ef9844ed5f7a47ca55882e4e8fb43818e46d43"


def _download() -> dict:
    """The pinned private Codex CLI download for this platform (no network access)."""
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
    system = {"Windows": "pc-windows-msvc", "Darwin": "apple-darwin", "Linux": "unknown-linux-musl"}
    triple = f"{arch}-{system.get(platform.system())}"
    if triple not in PINNED_SHA256:
        raise ValidationError(
            "This platform has no pinned download. Install Codex CLI manually before running dot_bridge post-install."
        )
    name = "codex-" + triple
    asset = name + (".exe" if os.name == "nt" else ".tar.gz")
    url = f"https://github.com/openai/codex/releases/download/rust-v{CODEX}/{asset}"
    return {"triple": triple, "name": name, "asset": asset, "url": url, "sha256": PINNED_SHA256[triple]}


class _CodexPlan(dict):
    """Keep the file identities in memory, outside the public setup receipt."""

    stamps: dict[str, tuple[int, ...] | None]


class CodexDownloadError(ValidationError):
    """The release download failed before setup could continue."""


def _provision_codex(target: Path, plan: _CodexPlan) -> None:
    spec = _download()
    asset, name = spec["asset"], spec["name"]
    make_directory(target.parent, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as stage:
        archive = Path(stage) / asset
        try:
            with urllib.request.urlopen(spec["url"], timeout=120) as response, archive.open("wb") as output:
                shutil.copyfileobj(response, output)
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.IncompleteRead) as exc:
            raise CodexDownloadError(
                "Codex CLI download failed. Check the connection to the release site before retrying `dot_bridge post-install`."
            ) from exc
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != spec["sha256"]:
                raise ValidationError("Codex download failed checksum verification.")
        binary = archive
        if os.name != "nt":
            binary = Path(stage) / "codex"
            with tarfile.open(archive) as package:
                member = next(m for m in package if m.isfile() and Path(m.name).name == name)
                with package.extractfile(member) as src, binary.open("wb") as out:
                    shutil.copyfileobj(src, out)
            binary.chmod(0o755)
        if codex_binary_version(str(binary)) != CODEX:
            raise ValidationError("Unexpected Codex CLI version.")
        _publish_private(plan, target, binary)


def plan_codex(yes: bool) -> _CodexPlan:
    """What post-install does about the Codex CLI. The dry run shows it; the real run applies it.

    action: none (a compatible CLI is selected), install_private (download the pinned private CLI; `confirm`
    says the real run will ask first), remove_private (an older private copy is no longer used; only with
    --yes) or error (the real run stops with `error`).
    """
    out = _CodexPlan(
        minimum=CODEX,
        selected=None,
        compatible=False,
        candidates=[],
        private=None,
        notes=[],
        action="none",
        confirm=False,
        error=None,
        message="",
        download=None,
    )
    try:
        selection = resolve_codex()
    except AuthError as exc:
        out.update(action="error", error=str(exc), message=str(exc))
        return out
    shared = selection.to_dict()
    selected = {key: shared.pop(key) for key in ("path", "version", "source", "reason")}
    out.update(shared, selected=selected if selection.path else None)
    found = selection.path
    private = selection.private
    if private and not private["version"] and not selection.compatible:
        out.update(
            action="error",
            error="Cannot verify the private Codex CLI. Check --version before retrying post-install.",
        )
    elif found and not selection.version and selection.reason == "explicit":
        out.update(
            action="error",
            error=f"Could not verify the version of the explicitly selected CLI ({found}). Clear the CLI pin and run dot_bridge post-install to use the private CLI.",
        )
    elif found and selection.compatible:
        out["message"] = f"Codex CLI: {found} {selection.version} ({selection.source}, compatible)."
        if private and private["stale"]:
            out["notes"] = []
            if yes:
                out["action"] = "remove_private"
                out["message"] += f" Remove the older private copy {private['path']}."
            else:
                out["message"] += (
                    f" Keep the older private copy {private['path']}. Run dot_bridge post-install --yes to remove it."
                    " It leaves the cloud worker configuration alone."
                )
        elif private and not private["version"]:
            out["message"] += f" Keep the unverified private copy {private['path']}."
    elif found and selection.reason == "explicit":
        out.update(action="error", error=f"The explicit Codex CLI is outdated. Select version {CODEX} or newer.")
    else:
        out["notes"] = []
        out["action"] = "install_private"
        out["confirm"] = bool(selection.version) and not yes
        try:
            target = private_codex()
            spec = _download()
        except (KeyError, ValidationError) as exc:
            out.update(
                action="error",
                error=str(exc)
                if isinstance(exc, ValidationError)
                else "LOCALAPPDATA is not set. Set it before running dot_bridge post-install.",
            )
            out.update(message=out["error"], confirm=False)
            return out
        out["download"] = {
            "url": spec["url"],
            "sha256": spec["sha256"],
            "path": str(target),
            "creates_folder": not target.parent.is_dir(),
            "replaces": target.is_file(),
        }
        if found and not selection.version:
            out["message"] = (
                f"Skipping {found} because its version could not be verified. Install the private CLI {CODEX} to {target}."
            )
        elif found:
            out["message"] = (
                f"Codex {selection.version} ({found}) is older than {CODEX}. "
                + ("The real run asks to install" if out["confirm"] else "Install")
                + f" the private Codex CLI {CODEX} to {target}."
            )
        else:
            out["message"] = f"No Codex CLI found. Install the private Codex CLI {CODEX} to {target}."
    if out["action"] in ("install_private", "remove_private"):
        destination = (out["download"] or private)["path"]
        out.stamps = {path: binary_stamp(path) for path in (found, destination) if path}
        if Path(destination).is_symlink() or (
            out.stamps[destination] is not None and not private and destination != found
        ):
            out.update(
                action="error",
                confirm=False,
                error="Cannot verify the private CLI destination. Check the file before retrying post-install.",
            )
    if out["error"]:
        out["message"] = out["error"]
    return out


def _publish_private(plan: _CodexPlan, target: Path, binary: Path | None = None) -> None:
    # All homes share this CLI. Check again after staging and immediately before publication.
    try:
        with FileLock(str(target) + ".lock", timeout=10):
            from .runtime_env import invalidate_codex_probes

            invalidate_codex_probes(plan.stamps)
            _check_private_plan(plan)
            if binary is None:
                target.unlink()
            else:
                atomic_replace(binary, target)
    except Timeout as exc:
        from .lock_holder import refusal

        raise ValidationError(f"Another installer replaces the Codex CLI. {refusal(exc.lock_file)}") from exc


def _check_private_plan(plan: _CodexPlan) -> None:
    current = plan_codex(True)
    if (
        any(plan[key] != current[key] for key in ("action", "selected", "private"))
        or (plan["download"] or {}).get("path") != (current["download"] or {}).get("path")
        or plan.stamps != current.stamps
        or any(binary_stamp(path) != stamp for path, stamp in plan.stamps.items())
    ):
        raise ValidationError("The Codex selection or file changed. Repeat dot_bridge post-install.")


def _decision(prompt, as_json):
    try:
        if as_json or sys.stdin is None or not sys.stdin.isatty():
            return None
        print(prompt + " [y/N] ", end="", flush=True)
        reply = sys.stdin.readline()
    except (AttributeError, EOFError, OSError, ValueError):
        return None
    return reply.strip().lower() in {"y", "yes"} if reply else None


def _apply_codex(plan: _CodexPlan, *, as_json: bool) -> Path | None:
    if plan["action"] == "error":
        raise ValidationError(plan["error"])
    if plan["action"] == "install_private":
        if plan["confirm"]:
            version = (plan["selected"] or {}).get("version")
            decision = _decision(f"Codex {version} is outdated. Install private {CODEX}?", as_json)
            if decision is None:
                return None
            if not decision:
                raise ValidationError("Upgrade declined.")
        target = Path(plan["download"]["path"])
        _check_private_plan(plan)
        _provision_codex(target, plan)
        return target
    if plan["action"] == "remove_private":
        target = Path(plan["private"]["path"])
        _publish_private(plan, target)
        plan["message"] = f"Codex CLI: {plan['selected']['path']}. Removed the older private copy {target}."
    return Path(plan["selected"]["path"])


def _documents(rows: dict) -> dict:
    return {key: dict(row) for key, row in rows.items()}


def plan_post_install(home: Path, *, yes: bool, uninstall: bool, no_agents_md=False, force=False) -> dict:
    """One plan for both modes: Codex CLI, MCP entry, documents and sign-in, in the order the real run applies
    them. Raises ValidationError for a document conflict on uninstall (strict reconciliation)."""
    from .documentation import refresh

    mcp = update_codex_config(home, dry_run=True, bootstrap=True, uninstall=uninstall)
    plan = {
        "command": "post-install",
        "codex_home": str(home),
        "uninstall": uninstall,
        "codex_cli": None if uninstall else plan_codex(yes),
        "mcp": {k: mcp[k] for k in ("config_path", "status", "changed", "switching", "action")},
        "documents": None,
        "sign_in": None if uninstall else {"action": "check", "detail": "After setup, doctor checks sign-in."},
    }
    if mcp.get("gateway_task"):
        plan["gateway_task"] = mcp["gateway_task"]
    if mcp.get("provider_advice"):
        plan["provider_advice"] = mcp["provider_advice"]
    if not uninstall and plan["codex_cli"]["error"]:
        plan["mcp"].update(status="blocked", action="blocked", changed=False, switching=None)
        plan["sign_in"] = {
            "action": "blocked",
            "detail": "Resolve the Codex error before running dot_bridge post-install.",
        }
    elif uninstall:
        plan["documents"] = _documents(refresh(home, preview=True, remove=True, strict=True))
    else:
        plan["documents"] = _documents(refresh(home, preview=True, no_agents_md=no_agents_md, force=force))
    return plan


def _client_entries(home, *, apply):
    """The saved entries of all accounts. The one of this home is in `mcp`."""
    from .client_entries import repair_known
    from .install_mcp import launcher_command
    from .profiles import discover_profiles

    try:
        homes = [profile.codex_home for profile in discover_profiles()]
    except ValidationError:
        homes = []
    homes = list(dict.fromkeys(Path(h).resolve() for h in [home, *homes]))
    return repair_known(homes, launcher_command(), apply=apply)


def _kept_edits(plan):
    return any(row["problem"] and row["problem"] != "unmanaged guidance" for row in (plan["documents"] or {}).values())


def _render_document(key, row):
    detail = row["problem"] or row["action"]
    if summary := row.get("diff_summary"):
        detail += f" (local lines +{summary['added']} -{summary['removed']})"
    print(key, detail, row["path"])
    if row.get("backup_path"):
        print("Backup", row["backup_path"])


def _render_entries(plan):
    from .client_entries import advice

    files = plan.get("client_entries") or {}
    for path, rows in files.items():
        for row in rows:
            if row["action"] == "repaired":
                print(f"Repaired the client entry {row['name']} in {path}. Restart that client.")
    for line in advice(files):
        print(line)


def _render(plan: dict) -> None:
    if plan.get("gateway_task"):
        print(plan["gateway_task"])
    if plan.get("provider_advice"):
        print(plan["provider_advice"])
    if plan["mcp"]["switching"]:
        print(plan["mcp"]["switching"])
    codex = plan.get("codex_cli")
    if codex:
        print(codex["message"])
        if codex["error"]:
            return
    for key, row in (plan["documents"] or {}).items():
        _render_document(key, row)
    print("MCP detach" if plan["uninstall"] else "MCP setup", plan["mcp"]["status"])
    _render_entries(plan)
    if plan.get("still_connected"):
        print("Before you remove the tool, end what still needs it:")
        for line in plan["still_connected"]:
            print(line)
    if plan["uninstall"] and (own := private_codex()).is_file():
        size = own.stat().st_size // 1_000_000
        print(f"The private Codex CLI stays for other profiles: {own} ({size} MB). Delete it if none uses it.")


def post_install(
    home: Path, *, yes: bool, dry_run: bool, uninstall: bool, as_json: bool = False, no_agents_md=False, force=False
) -> int:
    def emit(payload: dict) -> None:
        if as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))

    if uninstall:
        if force:
            raise ValidationError("--force is for setup only. Omit it with --uninstall.")
        # Strict reconciliation plans the entire bundle before changing any file.
        # A conflict must leave the MCP command available for a later repair. Another command's entry is
        # refused before any plan.
        update_codex_config(home, dry_run=True, bootstrap=True, uninstall=True)
        plan = None
        try:
            plan = plan_post_install(home, yes=yes, uninstall=True)
            plan["mode"] = "dry_run" if dry_run or not home.exists() else "apply"
            if plan["mode"] == "apply":
                from .documentation import refresh

                with config_lock(home):
                    update_codex_config(home, dry_run=True, bootstrap=True, uninstall=True)
                    plan["documents"] = _documents(refresh(home, remove=True, strict=True))
                    result = update_codex_config(home, bootstrap=True, uninstall=True)
                    plan["mcp"] = {key: result[key] for key in plan["mcp"]}
        except (ValidationError, OSError) as exc:
            message = f"Incomplete detach. Keep the tool installed and resolve the conflict: {exc}"
            if as_json:
                emit(
                    {
                        **(plan or {"command": "post-install", "uninstall": True}),
                        "error": message,
                        "exit_code": INCOMPLETE_DETACH,
                    }
                )
            else:
                print(message, file=sys.stderr)
            return INCOMPLETE_DETACH
        from .client_entries import still_connected
        from .install_mcp import launcher_command

        plan.update(exit_code=0, still_connected=still_connected(home, launcher_command()))
        if as_json:
            emit(plan)
        else:
            _render(plan)
        return 0

    plan = plan_post_install(home, yes=yes, uninstall=False, no_agents_md=no_agents_md, force=force)
    codex_plan = plan["codex_cli"]
    if dry_run:
        plan["client_entries"] = _client_entries(home, apply=False)
        plan["mode"] = "dry_run"
        code = (
            1
            if codex_plan["action"] == "error"
            else NEEDS_CONFIRMATION
            if codex_plan["confirm"]
            else int(_kept_edits(plan))
        )
        plan["exit_code"] = code
        if as_json:
            emit(plan)
        else:
            _render(plan)
        return code
    plan["mode"] = "apply"
    selected = codex_plan.get("selected")
    if not as_json and selected and not selected["version"] and codex_plan["action"] == "install_private":
        print(codex_plan["message"])
    try:
        codex = _apply_codex(codex_plan, as_json=as_json)
    except CodexDownloadError as exc:
        plan.update(status="codex_download_failed", exit_code=CODEX_DOWNLOAD_FAILED, error=str(exc))
        if as_json:
            emit(plan)
        else:
            print(str(exc), file=sys.stderr)
        return CODEX_DOWNLOAD_FAILED
    if codex is None:
        plan.update(mode="needs_confirmation", exit_code=NEEDS_CONFIRMATION)
        if as_json:
            emit(plan)
        else:
            _render(plan)
            print("Run post-install interactively or use --yes to accept the plan.")
        return NEEDS_CONFIRMATION
    if not as_json:
        print(
            codex_plan["message"]
            if codex_plan["action"] != "install_private"
            else f"Installed Codex CLI {CODEX} at {codex}."
        )
    from .fileio import make_profile_home

    make_profile_home(home)
    from .documentation import refresh

    with config_lock(home):
        result = update_codex_config(home, bootstrap=True)
        plan["mcp"] = {key: result[key] for key in plan["mcp"]}
        plan["documents"] = _documents(refresh(home, no_agents_md=no_agents_md, force=force))
    plan.pop("gateway_task", None)
    if result.get("gateway_task"):
        plan["gateway_task"] = result["gateway_task"]
        if not as_json:
            print(result["gateway_task"])
    if result.get("provider_advice") and not as_json:
        print(result["provider_advice"])
    if result["switching"] and not as_json:
        print(result["switching"])
    plan["client_entries"] = _client_entries(home, apply=True)
    if result.get("other_entries"):
        plan["client_entries"][result["config_path"]] = result[
            "other_entries"
        ]  # Written above, with this home's entry.
    plan["codex_cli"]["used"] = str(codex)
    if not as_json:
        for key, row in plan["documents"].items():
            if row["problem"] or row.get("diff_summary"):
                _render_document(key, row)
        print("MCP setup", result["status"])
        _render_entries(plan)

    code = _check_sign_in(plan, home, codex)
    if code == 0:
        code = _offer_cloud_update(plan, home, yes=yes, as_json=as_json) or int(_kept_edits(plan))
    plan["exit_code"] = code
    if as_json:
        emit(plan)
    else:
        print(plan["sign_in"]["detail"])
    return code


def _offer_cloud_update(plan: dict, home: Path, *, yes: bool, as_json: bool) -> int:
    """Offer an update of a working configuration with the setup of an older release. Name other changes."""
    from .cloud_worker_env import OTHERS_RUN, SETUP_CHANGE

    command = [sys.executable, "-I", "-m", "dot_bridge", "--codex-home", str(home), "configuration"]
    try:
        check = subprocess.run([*command, "verify", "--json"], capture_output=True, timeout=90, **BACKGROUND)
        if check.returncode not in (0, 1):
            return 0
        report = json.loads(check.stdout)
        if report.get("upgrade_available") is not True and report.get("next_call") != "dot_bridge configuration update":
            return 0
    except (subprocess.SubprocessError, OSError, ValueError, TypeError, AttributeError):
        return 0  # Optional remote check. Keep the local installation usable.
    hint = f"dot_bridge --codex-home {_shell_path(home)} configuration update"
    revision = report.get("upgrade_revision")
    if (
        report.get("upgrade_available") is not True
        or not isinstance(revision, str)
        or not re.fullmatch("[a-f0-9]{64}", revision)
    ):
        changes = report.get("differences")
        if not isinstance(changes, list) or not changes:
            return 0
        fields = ", ".join(
            k for k in ("installer", "start skill", "working directory", "network policy") if k in changes
        )
        detail = f"Changed {fields or 'configuration'}. Review customizations before running `{hint}` manually."
        plan["cloud_update"] = {"status": "manual", "command": hint, "detail": detail}
        if not as_json:
            print(detail)
        return 0
    detail = (
        "The cloud worker configuration works. Its setup is from an older release. "
        f"Optional: run `{hint}` (usually 2 to 4 minutes). {OTHERS_RUN} "
        f"Releases before {SETUP_CHANGE[0]} cannot use it after that, on any computer of the account."
    )
    offer = plan["cloud_update"] = {"status": "offered", "command": hint, "detail": detail}
    if not as_json:
        print(detail)
    # The update closes the way back for every bridge of the account, so --yes alone never starts it.
    if yes or not _decision("Update it now?", as_json):
        return 0
    try:
        result = subprocess.run(
            [*command, "update", "--if-release", revision, "--json"], capture_output=True, timeout=1900, **BACKGROUND
        )
        data = json.loads(result.stdout) if result.returncode == 0 else {}
        status = data.get("status")
    except (subprocess.SubprocessError, OSError, TypeError, ValueError, AttributeError):
        status = None
    if status in ("published_cleanup_pending", "cleanup_pending"):
        action = data.get("next_call")
        if not isinstance(action, str) or not re.fullmatch(
            r"dot_bridge (?:env gc(?: --recheck [a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127})?|configuration (?:update|verify))",
            action,
        ):
            action = "dot_bridge configuration verify"
        detail = (
            "Cloud configuration published. " if status == "published_cleanup_pending" else ""
        ) + f"Cleanup pending. Run `{action}`."
        offer.update(status=status, cleanup={"state": "cleanup_pending"}, next_call=action, detail=detail)
    elif status == "published":
        offer.update(status="published", detail="Cloud configuration published.")
    else:
        offer.update(status="failed", detail="Cloud update unconfirmed. Run `dot_bridge configuration verify`.")
    if not as_json:
        print(offer["detail"])
    return SETUP_FAILED if offer["status"] == "failed" else 0


def _ps_quoted(text) -> str:
    # PowerShell also takes the typographic single quotes for a quote.
    return "'" + re.sub(r"['\u2018-\u201b]", r"\g<0>\g<0>", str(text)) + "'"


def _shell_path(path: Path) -> str:
    from .msys_paths import windows_line

    if os.name == "nt":
        return windows_line([str(path)]) or _ps_quoted(path)
    return shlex.quote(str(path))


def _login_script(home, codex) -> str:
    program = codex if codex == "codex" else f"& {_ps_quoted(codex)}"
    return f"Set-Item Env:CODEX_HOME {_ps_quoted(home)}; {program} login"


def windows_login(home, codex) -> str:
    """One line for Command Prompt, both PowerShells and Git Bash. It has no `$`, which some of them would replace.

    There is no form for one shell: nothing tells for sure in which one a person types."""
    script = _login_script(home, codex)
    if re.search(r'[$`"\u201c-\u201e]', script):  # Such a path is only safe in PowerShell.
        restore = "$env:CODEX_HOME=$oldHome"
        return f"& {{ $oldHome=$env:CODEX_HOME; try {{ {script} }} finally {{ {restore} }} }}"
    return f'powershell -NoProfile -Command "{script}"'


def _login_command(home: Path, codex: Path, *, powershell=None) -> str:
    if os.name == "nt" if powershell is None else powershell:
        return windows_login(home, codex)
    return f"CODEX_HOME={shlex.quote(str(home))} {shlex.quote(str(codex))} login"


class SignInStep(NamedTuple):
    command: str
    argv: list[str]
    sh: str


def sign_in_step(home: Path, binary=...) -> SignInStep:
    """Use the same profile and verified executable as doctor, including private installations."""
    if binary is ...:
        from .runtime_env import find_codex_binary

        try:
            binary = find_codex_binary()
        except AuthError:
            binary = None
    if not binary:
        argv = ["dot_bridge", "--codex-home", str(home), "post-install"]
        return SignInStep(f"dot_bridge --codex-home {_shell_path(home)} post-install", argv, shlex.join(argv))
    command = _login_command(home, Path(binary))
    sh = _login_command(home, Path(binary), powershell=False)
    if os.name == "nt":
        argv = ["powershell.exe", "-NoProfile", "-Command", _login_script(home, binary)]
    else:
        argv = ["env", *shlex.split(sh)]
    return SignInStep(command, argv, sh)


def partial_sign_in(profile, home, report, *, as_json, stream=None, command=None):
    """Keep local evidence and tell the person which profile needs attention."""
    command = command or sign_in_step(home).command
    if as_json:
        report["next_command"] = command
    else:
        print(
            f"Partial result: no sign-in for {profile}\nRun `{command}`.",
            file=sys.stderr if stream is None else stream,
        )


def _check_sign_in(plan: dict, home: Path, codex: Path) -> int:
    # Keep the applied receipt even if doctor fails. Never copy arbitrary subprocess output.
    bridge = f"dot_bridge --codex-home {_shell_path(home)}"
    status = None
    try:
        check = subprocess.run(
            [sys.executable, "-I", "-m", "dot_bridge", "--codex-home", str(home), "doctor", "--local-only", "--json"],
            capture_output=True,
            timeout=90,
            **BACKGROUND,
        )
        status = check.returncode
        report = json.loads(check.stdout)
        issues = report["issues"]
        auth = report["auth"]
        if (
            not isinstance(issues, list)
            or not all(isinstance(i, str) for i in issues)
            or not isinstance(auth, dict)
            or status != int(bool(issues))
        ):
            raise ValueError
        error = auth.get("error")
        expired = auth.get("claims", {}).get("expired")
        if (error is not None and (not isinstance(error, str) or not error or error not in issues)) or (
            not error and (not isinstance(expired, bool) or (expired and not issues))
        ):
            raise ValueError
        pending = bool(report.get("environments", {}).get("pending"))
    except (subprocess.SubprocessError, OSError, ValueError, TypeError, KeyError, AttributeError):
        plan["doctor"] = {"exit_code": status, "issues": None}
        plan["sign_in"] = {
            "action": "failed",
            "detail": f"Doctor could not complete the local check. Run `{bridge} doctor --local-only`.",
        }
        return SETUP_FAILED
    plan["doctor"] = {"exit_code": status, "issues": len(issues)}
    if error or expired:
        step = sign_in_step(home, codex).command
        detail = f"Sign-in expired or unavailable. Run `{step}`. Then run `{bridge} post-install` again."
        action = "sign_in"
        code = 10 if len(issues) == 1 and not pending else 5
    elif issues or pending:
        action, code = "failed", SETUP_FAILED
        detail = f"Doctor found setup issues. Run `{bridge} doctor --local-only`."
    else:
        action, code = "none", 0
        detail = "Local sign-in detected. Restart your MCP client after changes."
    if pending:
        detail += f" Environment cleanup remains pending. Run `{bridge} env gc`. Check pending."
    plan["sign_in"] = {"action": action, "detail": detail}
    return code
