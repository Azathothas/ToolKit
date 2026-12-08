"""Whether the installed packages are the ones uv.lock asks for: the launchers' `uv sync --check`, in-process.

The launchers sync before every run and say when that failed with the
installed packages differing from uv.lock. A process started without them
(a Task Scheduler task running the checkout's pythonw.exe, a systemd unit)
gets no sync: after a pull that moves a dependency it would run new source on
old packages. `keepalive resume` and `doctor` ask this module instead. Only
the project's own dependencies count (the dev group does not), with their
markers evaluated for this interpreter, as `uv sync --frozen --check
--no-install-project --inexact` counts them.
"""

from __future__ import annotations

import re
from pathlib import Path

PROJECT = "gc-profile"


def lock_file() -> Path | None:
    """The checkout's uv.lock, or None when this is an installed copy (no checkout around it)."""
    candidate = Path(__file__).resolve().parents[2] / "uv.lock"
    return candidate if candidate.is_file() else None


def _normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _applies(marker: str | None) -> bool:
    if not marker:
        return True
    try:
        from packaging.markers import Marker

        return bool(Marker(marker).evaluate())
    except Exception:  # noqa: BLE001 (no packaging, or a marker it cannot read: count the dependency)
        return True


def _same_version(installed: str, locked: str) -> bool:
    try:
        from packaging.version import Version

        return Version(installed) == Version(locked)
    except Exception:  # noqa: BLE001
        return installed == locked


def lock_mismatches(lock: Path | None = None) -> list[str] | None:
    """What differs between the installed packages and uv.lock ("name: installed X, uv.lock Y", "name: not
    installed (uv.lock Y)"); [] when nothing does; None when there is no uv.lock to compare with, or it
    cannot be read."""
    import tomllib
    from importlib import metadata

    lock = lock or lock_file()
    if lock is None:
        return None
    try:
        data = tomllib.loads(Path(lock).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    packages: dict[str, list[dict]] = {}
    for package in data.get("package", []):
        if isinstance(package, dict) and package.get("name"):
            packages.setdefault(_normal(package["name"]), []).append(package)
    root = next(iter(packages.get(PROJECT, [])), None)
    if root is None:
        return None
    problems: list[str] = []
    seen: set[tuple[str, str | None]] = set()
    queue = [dict(dep, extra=list(dep.get("extra") or [])) for dep in root.get("dependencies", [])]
    while queue:
        dep = queue.pop(0)
        name = _normal(dep.get("name", ""))
        if not name or not _applies(dep.get("marker")):
            continue
        candidates = packages.get(name, [])
        if dep.get("version"):
            candidates = [c for c in candidates if c.get("version") == dep["version"]] or candidates
        key = (name, ",".join(sorted(dep.get("extra") or [])) or None)
        if key in seen or not candidates:
            continue
        seen.add(key)
        versions = [c.get("version") for c in candidates if c.get("version")]
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            problems.append(f"{name}: not installed (uv.lock {' or '.join(versions) or '?'})")
            installed = None
        if installed is not None and versions and not any(_same_version(installed, v) for v in versions):
            problems.append(f"{name}: installed {installed}, uv.lock {' or '.join(versions)}")
        for candidate in candidates:
            queue.extend(candidate.get("dependencies", []))
            optional = candidate.get("optional-dependencies") or {}
            for extra in dep.get("extra") or []:
                queue.extend(optional.get(extra, []))
    return list(dict.fromkeys(problems))
