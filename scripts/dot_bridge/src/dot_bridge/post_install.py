# SPDX-License-Identifier: 0BSD
"""Low-resource CLI setup. Leave account, provider and cloud setup to their own commands."""

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

from .errors import ValidationError
from .install_mcp import config_lock, update_codex_config
from .runtime_env import MIN_CODEX_CLI_VERSION, codex_binary_version, private_codex, resolve_codex

CODEX = MIN_CODEX_CLI_VERSION
INCOMPLETE_DETACH = 6
# A dry run whose real run would stop to ask before downloading the private Codex CLI.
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
        raise ValidationError("Install the Codex CLI for this platform first.")
    name = "codex-" + triple
    asset = name + (".exe" if os.name == "nt" else ".tar.gz")
    url = f"https://github.com/openai/codex/releases/download/rust-v{CODEX}/{asset}"
    return {"triple": triple, "name": name, "asset": asset, "url": url, "sha256": PINNED_SHA256[triple]}


def _provision_codex(target: Path) -> None:
    spec = _download()
    asset, name = spec["asset"], spec["name"]
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as stage:
        archive = Path(stage) / asset
        with urllib.request.urlopen(spec["url"], timeout=120) as response, archive.open("wb") as output:
            shutil.copyfileobj(response, output)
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
        binary.replace(target)


def plan_codex(yes: bool) -> dict:
    """What post-install does about the Codex CLI. The dry run shows it; the real run applies it.

    action: none (a compatible CLI is selected), install_private (download the pinned private CLI; `confirm`
    says the real run will ask first), remove_private (an older private copy is no longer used; only with
    --yes) or error (the real run stops with `error`).
    """
    selection = resolve_codex()
    out = {
        "minimum": CODEX,
        "selected": None,
        "compatible": selection.compatible,
        "candidates": [dict(c) for c in selection.candidates],
        "private": selection.private,
        "notes": list(selection.notes),
        "action": "none",
        "confirm": False,
        "error": None,
        "message": "",
        "download": None,
    }
    if selection.path:
        out["selected"] = {
            "path": selection.path,
            "version": selection.version,
            "source": selection.source,
            "reason": selection.reason,
        }
    found = selection.path
    if found and not selection.version:
        out.update(action="error", error="Could not determine Codex CLI version.")
    elif found and selection.compatible:
        out["message"] = f"Codex CLI: {found} {selection.version} ({selection.source}, compatible)."
        private = selection.private
        if private and private["stale"]:
            if yes:
                out["action"] = "remove_private"
                out["message"] += f" Remove the older private copy {private['path']}."
            else:
                out["message"] += (
                    f" The older private copy {private['path']} is not used. "
                    "Run `dot_bridge post-install --yes` to remove it."
                )
    elif found and selection.reason == "explicit":
        out.update(action="error", error=f"The explicit Codex CLI is outdated. Select version {CODEX} or newer.")
    else:
        out["action"] = "install_private"
        out["confirm"] = bool(found) and not yes
        try:
            target = private_codex()
            spec = _download()
        except (KeyError, ValidationError) as exc:
            out.update(
                action="error", error=str(exc) if isinstance(exc, ValidationError) else "LOCALAPPDATA is not set."
            )
            return out
        out["download"] = {
            "url": spec["url"],
            "sha256": spec["sha256"],
            "path": str(target),
            "creates_folder": not target.parent.is_dir(),
            "replaces": target.is_file(),
        }
        if found:
            out["message"] = (
                f"Codex {selection.version} ({found}) is older than {CODEX}. "
                + ("The real run asks to install" if out["confirm"] else "Install")
                + f" the private Codex CLI {CODEX} to {target}."
            )
        else:
            out["message"] = f"No Codex CLI found. Install the private Codex CLI {CODEX} to {target}."
    if out["error"]:
        out["message"] = out["error"]
    return out


def _apply_codex(plan: dict, *, as_json: bool) -> Path:
    if plan["action"] == "error":
        raise ValidationError(plan["error"])
    if plan["action"] == "install_private":
        if plan["confirm"]:
            version = (plan["selected"] or {}).get("version")
            stream = sys.stderr if as_json else sys.stdout
            print(f"Codex {version} is outdated. Install private {CODEX}? [y/N] ", end="", flush=True, file=stream)
            if sys.stdin.readline().strip().lower() not in {"yes", "y"}:
                raise ValidationError("Upgrade declined.")
        target = Path(plan["download"]["path"])
        _provision_codex(target)
        return target
    if plan["action"] == "remove_private":
        Path(plan["private"]["path"]).unlink(missing_ok=True)
    return Path(plan["selected"]["path"])


def _documents(rows: dict) -> dict:
    return {key: dict(row) for key, row in rows.items()}


def plan_post_install(home: Path, *, yes: bool, uninstall: bool) -> dict:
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
        "sign_in": None
        if uninstall
        else {"action": "check", "detail": "The real run runs local doctor after setup and reports sign-in."},
    }
    if uninstall:
        plan["documents"] = _documents(refresh(home, preview=True, remove=True, strict=True))
    else:
        plan["documents"] = _documents(refresh(home, preview=True))
    return plan


def _render(plan: dict) -> None:
    if plan["mcp"]["switching"]:
        print(plan["mcp"]["switching"])
    codex = plan.get("codex_cli")
    if codex:
        print(codex["message"])
        for note in codex["notes"]:
            print(note)
    for key, row in (plan["documents"] or {}).items():
        print(key, row["problem"] or row["action"], row["path"])
    print("MCP detach" if plan["uninstall"] else "MCP setup", plan["mcp"]["status"])


def post_install(home: Path, *, yes: bool, dry_run: bool, uninstall: bool, as_json: bool = False) -> int:
    def emit(payload: dict) -> None:
        if as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))

    if uninstall:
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
                    plan["mcp"]["status"] = result["status"]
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
        plan["exit_code"] = 0
        if as_json:
            emit(plan)
        else:
            _render(plan)
        return 0

    plan = plan_post_install(home, yes=yes, uninstall=False)
    codex_plan = plan["codex_cli"]
    if dry_run:
        plan["mode"] = "dry_run"
        code = 1 if codex_plan["action"] == "error" else NEEDS_CONFIRMATION if codex_plan["confirm"] else 0
        plan["exit_code"] = code
        if as_json:
            emit(plan)
        else:
            _render(plan)
        return code
    plan["mode"] = "apply"
    if plan["mcp"]["switching"] and not as_json:
        print(plan["mcp"]["switching"])
    codex = _apply_codex(codex_plan, as_json=as_json)
    if not as_json:
        print(f"Codex CLI: {codex}")
    home.mkdir(parents=True, exist_ok=True)
    from .documentation import refresh

    result = update_codex_config(home, bootstrap=True)
    plan["mcp"]["status"] = result["status"]
    plan["documents"] = _documents(refresh(home))
    plan["codex_cli"]["used"] = str(codex)
    if not as_json:
        for key, row in plan["documents"].items():
            if row["problem"]:
                print(key, row["problem"])
        print("MCP setup", result["status"])

    # Capture the local report. Never echo profile details or invoke a live diagnostic.
    check = subprocess.run(
        [sys.executable, "-I", "-m", "dot_bridge", "--codex-home", str(home), "doctor", "--json"],
        capture_output=True,
        timeout=90,
    )
    report = json.loads(check.stdout)
    if "issues" not in report or check.returncode not in (0, 1):
        raise ValidationError("Run dot_bridge doctor locally to inspect the failure.")
    issues = report["issues"]
    auth_error = report["auth"].get("error")
    code = 10 if auth_error and issues == [auth_error] else 5 if issues else 0
    plan["sign_in"] = {
        "action": "sign_in" if auth_error else "none",
        "detail": f'Sign in yourself through Codex or run "{codex}" login for this home, then rerun post-install.'
        if auth_error
        else "Local sign-in detected. Restart your MCP client after changes.",
    }
    plan["doctor"] = {"exit_code": check.returncode, "issues": len(issues)}
    plan["exit_code"] = code
    if as_json:
        emit(plan)
    else:
        print(f"dot_bridge doctor: exit {check.returncode}, {len(issues)} issue(s)")
        print(plan["sign_in"]["detail"])
    return code
