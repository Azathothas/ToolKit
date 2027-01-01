# SPDX-License-Identifier: 0BSD
"""Resolve resources and command paths for a wheel or an editable checkout."""

import filecmp
import functools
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


def program_files():
    """The files of this package, the public command and the selected release. An update replaces one of them, and a
    process that started before it goes on with the old program."""
    from .release_layout import VERSIONS, install_root

    found = []
    for folder in (Path(__file__).parent, Path(__file__).parent / "guest_kit"):
        with os.scandir(folder) as entries:
            marks = ((entry.path, entry.stat()) for entry in entries if entry.is_file())
            found += [(path, mark.st_mtime_ns, mark.st_size) for path, mark in marks]
    for path in (installed_command(), install_root() / VERSIONS / "current"):
        try:
            mark = path.stat()
            found.append((str(path), mark.st_mtime_ns, mark.st_size))
        except OSError:
            found.append((str(path), 0, -1))
    return sorted(found)


@functools.cache
def running_build() -> str:
    """Tells the program of this process from another one. Asked first when the process starts its work."""
    try:
        return hashlib.sha256(repr(program_files()).encode()).hexdigest()[:12]
    except OSError:
        return ""  # An update replaces the files right now.


def is_selected() -> bool:
    """False: a new command would run another installation than this process. An update can keep the old one."""
    from .release_layout import VERSIONS, install_root, selected

    try:
        root = install_root()
        if tag := selected(root / VERSIONS):
            return Path(sys.prefix) == root / VERSIONS / tag / "tools/dot-bridge"
        public = installed_command()
        own = Path(sysconfig.get_path("scripts")) / public.name
        # uv links on POSIX and copies on Windows, where the file names the Python of its installation.
        if Path(sys.prefix) != root:
            return False
        if public.samefile(own) or filecmp.cmp(public, own, shallow=False):
            return True
        from .upgrade_install import pending_launcher

        return os.name == "nt" and not public.is_symlink() and pending_launcher(root, public, own)
    except (OSError, ValueError, KeyError):
        return True  # An update that is under way, or no installation of uv.


def verify_tool(root: str, bin_dir: str, *, allow_pending: bool = False) -> str:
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
                from .upgrade_install import pending_launcher

                if not (
                    allow_pending
                    and os.name == "nt"
                    and not target.is_symlink()
                    and pending_launcher(prefix, target, local)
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


def version_info() -> dict:
    direct = json.loads(DIST.read_text("direct_url.json") or "{}")
    vcs = direct.get("vcs_info", {})
    url = urlsplit(direct.get("url", ""))
    source = CHECKOUT.get("root") or vcs.get("requested_revision") or vcs.get("commit_id")
    if not source:
        source = url2pathname(url.path) if url.scheme == "file" else str(DIST.locate_file(""))
    commit = build_commit()
    report = {
        "version": __version__,
        **({"commit": commit} if commit else {}),
        "source": source,
        "install": "checkout" if CHECKOUT else "tool",
        "launcher": str(installed_command().resolve()),
    }
    from .release_layout import VERSIONS, install_root

    root = install_root()
    candidate = root / VERSIONS / ("dot-bridge-v" + __version__)
    if Path(sys.prefix) == candidate / "tools/dot-bridge" and Path(sys.argv[0]).parent == candidate / "bin":
        from .updater import prepare_first_checks

        prepare_first_checks(root)
    if root != Path(sys.prefix) and any(
        (root / VERSIONS / name).is_file() for name in ("previous", "first-publication.json")
    ):
        from .updater import released_update_probe

        if state := released_update_probe(root):
            report["first_installation"] = state
    if os.name == "nt" and "first_installation" not in report:
        # The old launcher adds this state. A call that started before the publication passed it already.
        from .upgrade_install import replacement_stage

        try:
            waiting = (replacement_stage(root) / "publishing").exists()
            if waiting:  # The updater costs a tenth of a second to load. Nearly every query ends before it.
                from .updater import publication_under_way

                waiting = publication_under_way(root)
        except (OSError, ValueError):
            waiting = False  # A version query answers in any state of the installation.
        if waiting:
            report.update(
                publication_state="publication_deferred", publication_message="Launcher replacement is in progress."
            )
    return report
