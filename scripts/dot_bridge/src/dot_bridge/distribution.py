# SPDX-License-Identifier: 0BSD
"""Resolve resources and command paths for a wheel or an editable checkout."""

import filecmp
import hashlib
import json
import os
import sys
import sysconfig
import tomllib
from importlib import metadata, resources
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

from . import __version__
from .build_info import source_commit

DIST = metadata.distribution("dot-bridge")
CHECKOUT = json.loads(DIST.read_text("extra_metadata/checkout.json") or "{}")


def resource(name: str) -> Path:
    if CHECKOUT:
        if name in CHECKOUT:
            return Path(CHECKOUT[name])
        root = Path(CHECKOUT["root"]).parents[1]
        return root / name if name.startswith("skills/") else root / "skills" / name
    # uv installs unpacked wheels. These paths must outlive this process (scp and pwsh).
    return Path(str(resources.files("dot_bridge").joinpath("data", name)))


def installed_command() -> Path:
    """Use the public shim recorded by uv, preserving the symlink on POSIX."""
    filename = "dot_bridge.exe" if os.name == "nt" else "dot_bridge"
    from .release_layout import install_root

    receipt = install_root() / "uv-receipt.toml"
    if receipt.is_file():
        with receipt.open("rb") as stream:
            entries = tomllib.load(stream)["tool"]["entrypoints"]
        for entry in entries:
            target = Path(entry["install-path"])
            if target.is_absolute() and target.name == filename:
                return target
    return Path(sysconfig.get_path("scripts")) / filename


def verify_tool(root: str, bin_dir: str) -> str:
    """Called by the selected tool's own Python before a bootstrap invokes any public shim."""
    prefix = Path(root)
    receipt = prefix / "uv-receipt.toml"
    try:
        if prefix.resolve() != Path(sys.prefix).resolve() or receipt.is_symlink():
            raise ValueError
        raw = receipt.read_bytes()
        entries = tomllib.loads(raw.decode())["tool"]["entrypoints"]
        expected = Path(bin_dir)
        scripts = Path(sysconfig.get_path("scripts"))
        bridge = "dot_bridge.exe" if os.name == "nt" else "dot_bridge"
        seen = set()
        for row in entries:
            target = Path(row["install-path"])
            name = target.name
            if target.parent != expected or not target.is_absolute() or name in seen:
                raise ValueError
            if name.removesuffix(".exe") not in {"dot_bridge", "dot-bridge", "cg_profile"}:
                raise ValueError
            local = scripts / name
            # uv links on POSIX and can copy the launcher executable on Windows.
            if not target.samefile(local) and not (
                os.name == "nt" and not target.is_symlink() and filecmp.cmp(target, local, shallow=False)
            ):
                raise ValueError
            seen.add(name)
        if bridge not in seen:
            raise ValueError
    except (KeyError, TypeError, OSError, ValueError):
        raise SystemExit("The uv receipt and tool bin disagree. Check uv tool dir and uv tool dir --bin.") from None
    return hashlib.sha256(raw).hexdigest()


def build_commit() -> str | None:
    """The commit of an installation that is not the released tag of its version. No network."""
    if CHECKOUT:
        return source_commit(CHECKOUT["root"], __version__)
    vcs = json.loads(DIST.read_text("direct_url.json") or "{}").get("vcs_info")
    if vcs:
        return None if vcs.get("requested_revision") == f"dot-bridge-v{__version__}" else vcs.get("commit_id")
    try:
        return json.loads(resource("build.json").read_text(encoding="utf-8"))["commit"]
    except (OSError, ValueError, KeyError):
        return None


def version_info() -> dict[str, str]:
    direct = json.loads(DIST.read_text("direct_url.json") or "{}")
    vcs = direct.get("vcs_info", {})
    url = urlsplit(direct.get("url", ""))
    source = CHECKOUT.get("root") or vcs.get("requested_revision") or vcs.get("commit_id")
    if not source:
        source = url2pathname(url.path) if url.scheme == "file" else str(DIST.locate_file(""))
    commit = build_commit()
    return {
        "version": __version__,
        **({"commit": commit} if commit else {}),
        "source": source,
        "install": "checkout" if CHECKOUT else "tool",
        "launcher": str(installed_command().resolve()),
    }
