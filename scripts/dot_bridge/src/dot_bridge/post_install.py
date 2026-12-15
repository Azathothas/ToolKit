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
from .runtime_env import (
    MIN_CODEX_CLI_VERSION,
    codex_binary_version,
    compatible_codex,
    explicit_codex,
    find_codex_binary,
    private_codex,
)

CODEX = MIN_CODEX_CLI_VERSION
INCOMPLETE_DETACH = 6
PINNED_SHA256: dict[str, str] = {}
PINNED_SHA256["x86_64-unknown-linux-musl"] = "ce7f935d57c42f85e579062da33705e99bd1f88dd174d2abd866db077e63d22c"
PINNED_SHA256["aarch64-unknown-linux-musl"] = "191243322a421a9d6004051abae7258438566b726ac748d91a10c6aaf01bfeff"
PINNED_SHA256["x86_64-apple-darwin"] = "9e1e400b020b294c79b3b4ea9a29a7c55a87c7ad6a8d242cbda2ecb9a51a139d"
PINNED_SHA256["aarch64-apple-darwin"] = "3e43ec65bf306ff632639c68dda3be8569abae488898e5ac32fd33ddaf0338f1"
PINNED_SHA256["x86_64-pc-windows-msvc"] = "a7e945068d6eee4c2f6ffbaf0e7532fb1f2fbee787f87c967c0303d81a19b03b"
PINNED_SHA256["aarch64-pc-windows-msvc"] = "c47721f18544b3b6c55f1a8da2ef9844ed5f7a47ca55882e4e8fb43818e46d43"


def _provision_codex(target: Path) -> None:
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
    system = {"Windows": "pc-windows-msvc", "Darwin": "apple-darwin", "Linux": "unknown-linux-musl"}
    triple = f"{arch}-{system.get(platform.system())}"
    if triple not in PINNED_SHA256:
        raise ValidationError("Install the Codex CLI for this platform first.")
    name = "codex-" + triple
    asset = name + (".exe" if os.name == "nt" else ".tar.gz")
    url = f"https://github.com/openai/codex/releases/download/rust-v{CODEX}/{asset}"
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as stage:
        archive = Path(stage) / asset
        with urllib.request.urlopen(url, timeout=120) as response, archive.open("wb") as output:
            shutil.copyfileobj(response, output)
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != PINNED_SHA256[triple]:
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


def _ensure_codex(yes: bool) -> Path:
    found = find_codex_binary()
    if found:
        version = codex_binary_version(found)
        if not version:
            raise ValidationError("Could not determine Codex CLI version.")
        if compatible_codex(version):
            return Path(found)
        if explicit_codex(found):
            raise ValidationError(f"The explicit Codex CLI is outdated. Select version {CODEX} or newer.")
        if not yes:
            print(f"Codex {version} is outdated. Install private {CODEX}? [y/N] ", end="", flush=True)
            if sys.stdin.readline().strip().lower() not in {"yes", "y"}:
                raise ValidationError("Upgrade declined.")
    target = private_codex()
    _provision_codex(target)
    return target


def post_install(home: Path, *, yes: bool, dry_run: bool, uninstall: bool) -> int:
    options = dict(bootstrap=True, uninstall=uninstall)
    plan = update_codex_config(home, dry_run=True, **options)
    if plan["switching"]:
        print(plan["switching"])
    from .documentation import refresh

    if uninstall:
        # Strict reconciliation plans the entire bundle before changing any file.
        # A conflict must leave the MCP command available for a later repair.
        try:
            if dry_run or not home.exists():
                for key, row in refresh(home, preview=True, remove=True, strict=True).items():
                    print(key, row["action"])
            else:
                with config_lock(home):
                    update_codex_config(home, dry_run=True, **options)
                    refresh(home, remove=True, strict=True)
                    plan = update_codex_config(home, **options)
        except (ValidationError, OSError) as exc:
            print(f"Incomplete detach. Keep the tool installed and resolve the conflict: {exc}", file=sys.stderr)
            return INCOMPLETE_DETACH
        print("MCP detach", plan["status"])
        return 0
    if dry_run:
        for key, row in refresh(home, preview=True).items():
            print(key, row["problem"] or row["action"])
        print("MCP setup", plan["status"])
        return 0
    codex = _ensure_codex(yes)
    print(f"Codex CLI: {codex}")
    home.mkdir(parents=True, exist_ok=True)
    result = update_codex_config(home, **options)
    for key, row in refresh(home).items():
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
    print(f"dot_bridge doctor: exit {check.returncode}, {len(issues)} issue(s)")
    auth_error = report["auth"].get("error")
    if auth_error:
        print(f'Sign in yourself through Codex or run "{codex}" login for this home, then rerun post-install.')
    else:
        print("Local sign-in detected. Restart your MCP client after changes.")
    if auth_error and issues == [auth_error]:
        return 10
    return 5 if issues else 0
