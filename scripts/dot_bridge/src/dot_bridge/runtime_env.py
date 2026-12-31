# SPDX-License-Identifier: 0BSD
"""Runtime helpers: HTTP/2 client factory, version detection, Windows IANA TZ, and process cleanup.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import contextlib
import ctypes
import datetime as dt
import email.utils
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .cache import remember


from .windows_console import NO_WINDOW
from .native_exe import windows_image_problem
from .registry import process as bridge_env

if TYPE_CHECKING:
    import httpx

MIN_CODEX_CLI_VERSION = "0.177.4"
DEFAULT_CODEX_CLI_VERSION = MIN_CODEX_CLI_VERSION
DEFAULT_CODEX_DESKTOP_VERSION = "26.1209.2770.0"

# Built-in guesses, used only when nothing answers; doctor and gateway status say so loudly.
VERSION_TTL_SECONDS = 600.0

_SEMVER_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:\.\d+)?)\b")
_CACHE_LOCK = threading.Lock()
_VERSION_CACHE: dict[str, tuple[dict[str, Any], float]] = {}
_REFRESHING: dict[str, float] = {}
_BINARY_VERSIONS: dict[str, tuple[tuple[int, ...], str]] = {}
_H2_AVAILABLE: bool | None = None

# Standard Windows TimeZoneKeyName -> canonical IANA timezone mapping (CLDR subset covering major global zones).
WINDOWS_TO_IANA_TZ: dict[str, str] = {
    "UTC": "Etc/UTC",
    "GMT Standard Time": "Europe/London",
    "Greenwich Standard Time": "Atlantic/Reykjavik",
    "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Budapest",
    "Romance Standard Time": "Europe/Paris",
    "Central European Standard Time": "Europe/Warsaw",
    "E. Europe Standard Time": "Europe/Chisinau",
    "FLE Standard Time": "Europe/Kyiv",
    "GTB Standard Time": "Europe/Bucharest",
    "Turkey Standard Time": "Europe/Istanbul",
    "Russian Standard Time": "Europe/Moscow",
    "Eastern Standard Time": "America/New_York",
    "Central Standard Time": "America/Chicago",
    "Mountain Standard Time": "America/Denver",
    "US Mountain Standard Time": "America/Phoenix",
    "Pacific Standard Time": "America/Los_Angeles",
    "Alaskan Standard Time": "America/Anchorage",
    "Hawaiian Standard Time": "Pacific/Honolulu",
    "Atlantic Standard Time": "America/Halifax",
    "Newfoundland Standard Time": "America/St_Johns",
    "E. South America Standard Time": "America/Sao_Paulo",
    "Argentina Standard Time": "America/Buenos_Aires",
    "SA Pacific Standard Time": "America/Bogota",
    "Central Standard Time (Mexico)": "America/Mexico_City",
    "India Standard Time": "Asia/Kolkata",
    "Nepal Standard Time": "Asia/Kathmandu",
    "Pakistan Standard Time": "Asia/Karachi",
    "Bangladesh Standard Time": "Asia/Dhaka",
    "Sri Lanka Standard Time": "Asia/Colombo",
    "SE Asia Standard Time": "Asia/Bangkok",
    "Singapore Standard Time": "Asia/Singapore",
    "China Standard Time": "Asia/Shanghai",
    "Taipei Standard Time": "Asia/Taipei",
    "Tokyo Standard Time": "Asia/Tokyo",
    "Korea Standard Time": "Asia/Seoul",
    "Arabian Standard Time": "Asia/Dubai",
    "Arab Standard Time": "Asia/Riyadh",
    "Israel Standard Time": "Asia/Jerusalem",
    "Egypt Standard Time": "Africa/Cairo",
    "South Africa Standard Time": "Africa/Johannesburg",
    "E. Africa Standard Time": "Africa/Nairobi",
    "W. Central Africa Standard Time": "Africa/Lagos",
    "AUS Eastern Standard Time": "Australia/Sydney",
    "Cen. Australia Standard Time": "Australia/Adelaide",
    "E. Australia Standard Time": "Australia/Brisbane",
    "W. Australia Standard Time": "Australia/Perth",
    "New Zealand Standard Time": "Pacific/Auckland",
}


def reset_runtime_caches() -> None:
    """Clear cached version/HTTP2 probes (for unit tests)."""
    global _H2_AVAILABLE
    with _CACHE_LOCK:
        _VERSION_CACHE.clear()
        _BINARY_VERSIONS.clear()
        _H2_AVAILABLE = None


def is_http2_available() -> bool:
    """Return True if the optional `h2` package is importable for httpx HTTP/2."""
    global _H2_AVAILABLE
    with _CACHE_LOCK:
        if _H2_AVAILABLE is None:
            try:
                import h2  # noqa: F401

                _H2_AVAILABLE = True
            except ImportError:
                _H2_AVAILABLE = False
        return _H2_AVAILABLE


def make_httpx_client(
    *,
    timeout: float = 30.0,
    follow_redirects: bool = False,
    http2: bool | None = None,
) -> httpx.Client:
    """Build an httpx.Client enabling HTTP/2 by default when `h2` is installed.

    Every response's Date header feeds the server clock offset (see note_server_date).
    """
    import httpx

    from .rpc_log import configure_client

    use_h2 = is_http2_available() if http2 is None else (http2 and is_http2_available())

    return configure_client(
        httpx.Client(
            timeout=timeout,
            follow_redirects=follow_redirects,
            http2=use_h2,
            # Each connection carries one call at a time (network.OneCall), so parallel workers need more of them.
            # The library counts the busy ones against the idle limit too. Idle ones end after 5 seconds.
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=200),
            event_hooks={"response": [_note_response_date]},
        )
    )


def detect_codex_cli_version(*, codex_bin: str | None = None) -> str:
    """The Codex CLI version the bridge claims (UA, `/wham/models?client_version=`).

    `DOT_BRIDGE_CODEX_CLI_VERSION` wins; otherwise the version of the binary `resolve_codex` selects, the
    same binary every caller runs. `codex_cli_version_info` says which binary.
    """
    if codex_bin:
        version = codex_binary_version(codex_bin)
        return version or DEFAULT_CODEX_CLI_VERSION
    return str(codex_cli_version_info()["version"])


def codex_cli_version_info() -> dict[str, Any]:
    """Report the current selection. Only successful per-file probes are cached."""
    env_override = (bridge_env.get("DOT_BRIDGE_CODEX_CLI_VERSION") or "").strip()
    if env_override and _SEMVER_RE.fullmatch(env_override):
        return {"version": env_override, "source": "env", "path": None, "binary_source": None, "candidates": []}
    return _detect_cli_version_info()


def _detect_cli_version_info() -> dict[str, Any]:
    selection = resolve_codex()
    candidates = [{k: c[k] for k in ("path", "source", "version")} for c in selection.candidates]
    common = {"candidates": candidates, "notes": list(selection.notes), "private": selection.private}
    if not selection.version:
        return {
            "version": DEFAULT_CODEX_CLI_VERSION,
            "source": "default",
            "path": None,
            "binary_source": None,
            **common,
        }
    return {
        "version": selection.version,
        "source": "detected",
        "path": selection.path,
        "binary_source": selection.source,
        **common,
    }


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def binary_stamp(path: str) -> tuple[int, ...] | None:
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        return None
    return (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns)


def invalidate_codex_probes(paths) -> None:
    """Require fresh evidence before a private CLI replacement or removal."""
    with _CACHE_LOCK:
        for path in paths:
            _BINARY_VERSIONS.pop(os.path.normcase(os.path.abspath(path)), None)


def codex_binary_version(path: str) -> str | None:
    """Cache successful Codex responses only while the same file remains in place."""
    key = os.path.normcase(os.path.abspath(path))
    try:
        stamp = binary_stamp(path)
        if stamp is None:
            return None
        with _CACHE_LOCK:
            cached = _BINARY_VERSIONS.get(key)
            if cached and cached[0] == stamp:
                return cached[1]
        # Never run a file Windows cannot load: it can open a modal 16-bit dialog.
        if windows_image_problem(path):
            return None
        res = run_subprocess_tree_safe([path, "--version"], timeout=5.0)
        if res.returncode or stamp != binary_stamp(path):
            return None
        match = re.fullmatch(r"codex(?:-cli)?\s+(\d{1,9}(?:\.\d{1,9}){2,3})", (res.stdout or "").strip(), re.I)
        if not match:
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    version = match.group(1)
    with _CACHE_LOCK:
        remember(_BINARY_VERSIONS, key, (stamp, version))
    return version


def _ttl_cached(name: str, compute) -> dict[str, Any]:
    """Serve `compute()` for VERSION_TTL_SECONDS (monotonic). After that the stale value is
    served while one background thread re-detects, so no request waits on subprocesses."""
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _VERSION_CACHE.get(name)
        if entry is not None:
            value, stamp = entry
            if now - stamp < VERSION_TTL_SECONDS or now - _REFRESHING.get(name, float("-inf")) < VERSION_TTL_SECONDS:
                return value
            _REFRESHING[name] = now
            try:
                threading.Thread(target=_refresh_cached, args=(name, compute, now), daemon=True).start()
            except RuntimeError:
                _REFRESHING.pop(name, None)
            return value
    value = compute()
    with _CACHE_LOCK:
        _VERSION_CACHE[name] = (value, time.monotonic())
    return value


def _refresh_cached(name: str, compute, owner) -> None:
    try:
        from .recovery import track

        with track(None, "version_refresh"):
            value = compute()
        with _CACHE_LOCK:
            if _REFRESHING.get(name) == owner:
                _VERSION_CACHE[name] = (value, time.monotonic())
    finally:
        with _CACHE_LOCK:
            if _REFRESHING.get(name) == owner:
                _REFRESHING.pop(name, None)


_PACKAGE_REPOSITORY = (
    r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
)


def _package_repository_readable() -> bool:
    if os.name != "nt":
        return True
    import winreg  # type: ignore[import-not-found]

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PACKAGE_REPOSITORY) as root:
            return winreg.QueryInfoKey(root)[0] > 0
    except OSError:
        return False


def _scan_hkcu_codex_packages() -> list[tuple[tuple[int, ...], str, Path | None]]:
    """Read HKCU AppModel Repository Packages for OpenAI.Codex_* (works without admin ACL on WindowsApps)."""
    if os.name != "nt":
        return []
    found: list[tuple[tuple[int, ...], str, Path | None]] = []
    try:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PACKAGE_REPOSITORY) as root:
            idx = 0
            while True:
                try:
                    subkey_name = winreg.EnumKey(root, idx)
                except OSError:
                    break
                idx += 1
                if not subkey_name.startswith("OpenAI.Codex_"):
                    continue
                parts = subkey_name.split("_")
                if len(parts) < 2 or not _SEMVER_RE.fullmatch(parts[1]):
                    continue
                ver_str = parts[1]
                pkg_root: Path | None = None
                try:
                    with winreg.OpenKey(root, subkey_name) as sub:
                        val, _ = winreg.QueryValueEx(sub, "PackageRootFolder")
                        if isinstance(val, str) and val.strip():
                            pkg_root = Path(val.strip())
                except OSError:
                    pass  # a package without PackageRootFolder still gives its version
                found.append((_version_key(ver_str), ver_str, pkg_root))
    except OSError:
        pass  # no AppModel repository key: no packaged app for this user
    found.sort(key=lambda item: item[0])
    return found


def detect_codex_desktop_version(*, windows_apps_dir: Path | None = None) -> str:
    """The Codex Desktop version the bridge claims in its ASB user agent."""
    if windows_apps_dir is not None:
        return str(_detect_desktop_version_info(windows_apps_dir)["version"])
    return str(codex_desktop_version_info()["version"])


def codex_desktop_version_info() -> dict[str, Any]:
    """{version, source: env|registry|windows_apps|default}, re-detected every VERSION_TTL_SECONDS."""
    env_override = (bridge_env.get("DOT_BRIDGE_CODEX_DESKTOP_VERSION") or "").strip()
    if env_override and _SEMVER_RE.fullmatch(env_override):
        return {"version": env_override, "source": "env"}
    return _ttl_cached("desktop", lambda: _detect_desktop_version_info(None))


def _detect_desktop_version_info(windows_apps_dir: Path | None) -> dict[str, Any]:
    # Tier 1: HKCU AppModel registry (readable by standard non-admin Windows users).
    if windows_apps_dir is None:
        hkcu_pkgs = _scan_hkcu_codex_packages()
        if hkcu_pkgs:
            return {"version": hkcu_pkgs[-1][1], "source": "registry"}
    # Tier 2: Direct WindowsApps directory scan (when caller supplies dir or user has read ACL).
    candidates_dir = windows_apps_dir
    if candidates_dir is None and os.name == "nt":
        prog_files = bridge_env.get("PROGRAMFILES")
        if prog_files:
            candidates_dir = Path(prog_files) / "WindowsApps"
    versions: list[tuple[tuple[int, ...], str]] = []
    if candidates_dir is not None and candidates_dir.is_dir():
        try:
            for entry in os.scandir(candidates_dir):
                parts = entry.name.split("_")
                if entry.name.startswith("OpenAI.Codex_") and len(parts) >= 2 and _SEMVER_RE.fullmatch(parts[1]):
                    versions.append((_version_key(parts[1]), parts[1]))
        except OSError:
            pass  # WindowsApps is usually unreadable without admin; the default below is reported
    if versions:
        return {"version": max(versions)[1], "source": "windows_apps"}
    return {"version": DEFAULT_CODEX_DESKTOP_VERSION, "source": "default"}


def version_advisories(cli: dict[str, Any] | None = None, desktop: dict[str, Any] | None = None) -> list[str]:
    """Report actionable CLI warnings. Doctor reports the built-in Desktop value separately."""
    out: list[str] = []
    if cli is None:
        cli = codex_cli_version_info()
    if cli["source"] == "default":
        out.append(
            f"No Codex CLI returned a valid version. The built-in CLI version {cli['version']} may hide newer models. "
            "Check codex --version before running dot_bridge post-install."
        )
    out.extend(cli.get("notes") or ())
    return out


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return str(a).casefold() == str(b).casefold()


@dataclass(frozen=True)
class CodexCandidate:
    path: str
    source: str  # explicit | electron | private | package | path | bundle


def private_codex() -> Path:
    """CLI provisioned by post-install, independent of the uv tool environment."""
    if os.name == "nt":
        return Path(bridge_env["LOCALAPPDATA"]) / "DotBridge/tools/codex.exe"
    return Path(bridge_env.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "dot-bridge/tools/codex"


def codex_candidates(
    explicit: str | None = None,
    *,
    avoid_paths=None,
    reject_batch_shims: bool = False,
    which=None,
    package_roots=None,
) -> list[CodexCandidate]:
    """Discover candidates in tie-break order. Selection ranks them by version.

    explicit (argument, DOT_BRIDGE_CODEX_BIN, DOT_RECORDER_CODEX) -> Desktop Electron
    resources -> private post-install CLI -> OpenAI.Codex MSIX packages -> PATH -> macOS app bundle.
    Duplicates (same file) appear once. `avoid_paths` and CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH
    are skipped, so the exec wrapper never finds itself. `which`/`package_roots` are test seams.
    """
    avoid: list[Path] = list(avoid_paths or ())
    wrapper_env = (bridge_env.get("CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH") or "").strip()
    if wrapper_env:
        avoid.append(Path(wrapper_env))
    out: list[CodexCandidate] = []

    def _add(candidate: Path, source: str) -> None:
        if not candidate.is_file():
            return
        if reject_batch_shims and os.name == "nt" and candidate.suffix.lower() in (".cmd", ".bat"):
            return
        if any(_same_path(candidate, bad) for bad in avoid):
            return
        if any(_same_path(candidate, Path(seen.path)) for seen in out):
            return
        out.append(CodexCandidate(str(candidate), source))

    for name, raw in (
        ("--codex-bin", explicit),
        ("DOT_BRIDGE_CODEX_BIN", bridge_env.get("DOT_BRIDGE_CODEX_BIN")),
        ("DOT_RECORDER_CODEX", bridge_env.get("DOT_RECORDER_CODEX")),
    ):
        if raw and raw.strip():
            pin = Path(raw.strip()).expanduser()
            if any(_same_path(pin, bad) for bad in avoid):
                continue
            _add(pin, "explicit")
            if not out:
                from .errors import AuthError

                raise AuthError(
                    f"{name} does not point to a usable Codex file. Correct {name} and retry.",
                    code="refresh_unavailable",
                )
            break
    res_dir = (bridge_env.get("CODEX_ELECTRON_RESOURCES_PATH") or "").strip()
    if res_dir:
        for name in ("codex.exe", "codex"):
            _add(Path(res_dir) / name, "electron")
    if os.name != "nt" or bridge_env.get("LOCALAPPDATA"):
        _add(private_codex(), "private")
    if os.name == "nt" or package_roots is not None:
        for root in (package_roots or codex_package_roots)():
            for rel in _PACKAGED_CODEX_RELATIVE:
                _add(root / rel, "package")
    if which is not None:
        found = which("codex")
        if found:
            _add(Path(found), "path")
    else:
        names = ("codex.exe", "codex.cmd", "codex") if os.name == "nt" else ("codex",)
        for directory in (bridge_env.get("PATH") or "").split(os.pathsep):
            if directory.strip():
                for name in names:
                    _add(Path(directory.strip()) / name, "path")
    if sys.platform == "darwin":
        for app in (Path("/Applications"), Path.home() / "Applications"):
            _add(app / "Codex.app" / "Contents" / "Resources" / "codex", "bundle")
    return out


def compatible_codex(version: str | None) -> bool:
    return bool(version and _version_key(version) >= _version_key(MIN_CODEX_CLI_VERSION))


@dataclass(frozen=True)
class CodexSelection:
    """The one Codex CLI the bridge runs and reports. Every caller selects through `resolve_codex`."""

    path: str | None
    version: str | None
    source: str | None
    compatible: bool
    reason: str  # explicit | newest | first | none
    candidates: tuple[dict[str, Any], ...]
    # The post-install copy, when one exists: {path, version, selected, stale}.
    private: dict[str, Any] | None
    notes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "version": self.version,
            "source": self.source,
            "compatible": self.compatible,
            "minimum": MIN_CODEX_CLI_VERSION,
            "reason": self.reason,
            "candidates": [dict(c) for c in self.candidates],
            "private": dict(self.private) if self.private else None,
            "notes": list(self.notes),
        }


def resolve_codex(
    explicit: str | None = None,
    *,
    avoid_paths: set[Path] | None = None,
    reject_batch_shims: bool = False,
) -> CodexSelection:
    """Select the Codex CLI to run, and say why.

    An explicit choice (argument, DOT_BRIDGE_CODEX_BIN, DOT_RECORDER_CODEX) always wins. Otherwise the newest
    version among the discovered binaries wins; equal versions keep the `codex_candidates` order. Without any
    readable version, keep the first candidate for diagnostics. Setup refuses an unverified CLI.
    """
    found = codex_candidates(explicit, avoid_paths=avoid_paths, reject_batch_shims=reject_batch_shims)
    return _select_codex(found)


def refresh_order(found: list[CodexCandidate]) -> list[CodexCandidate]:
    """Try the selected CLI first, keeping the remaining fallback order."""
    if len(found) < 2 or found[0].source == "explicit":
        return found
    selected = _select_codex(found).path
    return sorted(found, key=lambda c: c.path != selected)


def _select_codex(found: list[CodexCandidate]) -> CodexSelection:
    rows = []
    for c in found:
        version = codex_binary_version(c.path)
        rows.append({"path": c.path, "source": c.source, "version": version, "compatible": compatible_codex(version)})
    chosen: dict[str, Any] | None = None
    reason = "none"
    if rows and rows[0]["source"] == "explicit":
        chosen, reason = rows[0], "explicit"
    elif rows:
        versioned = [r for r in rows if r["version"]]
        if versioned:
            best = max(_version_key(r["version"]) for r in versioned)
            chosen = next(r for r in versioned if _version_key(r["version"]) == best)
            reason = "newest"
        else:
            chosen, reason = rows[0], "first"
    private = next((r for r in rows if r["source"] == "private"), None)
    notes: list[str] = []
    private_row = None
    if private is not None:
        selected = chosen is private
        stale = bool(
            chosen
            and not selected
            and chosen["compatible"]
            and private["version"]
            and _version_key(private["version"]) < _version_key(chosen["version"])
        )
        private_row = {"path": private["path"], "version": private["version"], "selected": selected, "stale": stale}
        if stale and chosen:
            notes.append(
                f"The private Codex CLI {private['path']} ({private['version']}) is older than "
                f"{chosen['path']} ({chosen['version']}). "
                "Run dot_bridge post-install --yes to remove the private copy. "
                "It leaves the cloud worker configuration alone."
            )
    if chosen is not None and reason != "explicit" and chosen["version"] and not chosen["compatible"]:
        notes.append(
            f"The newest Codex CLI found, {chosen['path']} ({chosen['version']}), is older "
            f"than {MIN_CODEX_CLI_VERSION}. Run `dot_bridge post-install` to install a private copy."
        )
    return CodexSelection(
        path=chosen["path"] if chosen else None,
        version=chosen["version"] if chosen else None,
        source=chosen["source"] if chosen else None,
        compatible=bool(chosen and chosen["compatible"]),
        reason=reason,
        candidates=tuple(rows),
        private=private_row,
        notes=tuple(notes),
    )


def find_codex_binary(
    *,
    explicit: str | None = None,
    avoid_paths: set[Path] | None = None,
    reject_batch_shims: bool = False,
) -> str | None:
    """Return a verified command. Setup keeps an unverified path only for diagnostics."""
    selection = resolve_codex(explicit, avoid_paths=avoid_paths, reject_batch_shims=reject_batch_shims)
    return selection.path if selection.version else None


_PACKAGED_CODEX_RELATIVE = (
    Path("app") / "resources" / "codex.exe",
    Path("resources") / "codex.exe",
    Path("codex.exe"),
)


def _appx_install_locations() -> list[Path]:
    """Ask the Appx deployment service for OpenAI.Codex install locations (Windows only).

    The HKCU repository key can lack PackageRootFolder; Get-AppxPackage answers for the
    current user without read access to WindowsApps.
    """
    if os.name != "nt":
        return []
    shell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if not shell:
        return []
    script = "Get-AppxPackage -Name OpenAI.Codex | ForEach-Object { $_.InstallLocation }"
    try:
        res = run_subprocess_tree_safe([shell, "-NoProfile", "-NonInteractive", "-Command", script], timeout=15.0)
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    return [Path(line.strip()) for line in (res.stdout or "").splitlines() if line.strip()]


def codex_package_roots() -> list[Path]:
    """Newest-first OpenAI.Codex package roots: HKCU repository, then the Appx query (cached).

    The query starts a PowerShell and takes two seconds. The repository names every package of the user, so the query
    is only for a package without its folder there, or for a repository that nobody can read."""
    packages = _scan_hkcu_codex_packages()
    roots = [root for _v, _s, root in reversed(packages) if root is not None]
    if roots or (not packages and _package_repository_readable()):
        return roots
    cached = _ttl_cached("appx", lambda: {"roots": [str(p) for p in _appx_install_locations()]})
    return [Path(p) for p in cached["roots"]]


def locate_refresh_codex(
    explicit: str | None = None,
    *,
    which=None,
    package_roots=None,
) -> tuple[str, str]:
    """(path, source) of the selected Codex binary for refresh.

    An explicit setting (argument, else DOT_BRIDGE_CODEX_BIN) that names no file is an
    error, never a silent fallback.
    """
    found = locate_refresh_codex_all(explicit, which=which, package_roots=package_roots)
    return found[0].path, found[0].source


def locate_refresh_codex_all(
    explicit: str | None = None,
    *,
    which=None,
    package_roots=None,
) -> list[CodexCandidate]:
    """Try the selected CLI first, then the other candidates in discovery order."""
    from .errors import AuthError

    found = refresh_order(codex_candidates(explicit, which=which, package_roots=package_roots))
    if not found:
        raise AuthError(
            "No codex binary for token refresh: none configured, none on PATH, no OpenAI.Codex package. "
            "Set --codex-bin or DOT_BRIDGE_CODEX_BIN, or run `codex login` again.",
            code="refresh_unavailable",
        )
    return found


def codex_cli_user_agent() -> str:
    return f"codex_cli_rs/{detect_codex_cli_version()}"


# Process-local, profile scoped. Keep only the rejected version and method, never the payload.
_desktop_refusals = {}
_desktop_lock = threading.Lock()


def observe_desktop(home, agent, method, status, body=""):
    import json

    match = re.match(r"Codex Desktop/([0-9.]+) ", agent or "")
    if not home or not match:
        return
    version = match[1]
    with _desktop_lock:
        if status == 200:
            if _desktop_refusals.get(home, ())[:2] == (version, method):
                _desktop_refusals.pop(home, None)
            return
        if status not in (400, 403, 426):
            return
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict):
            error = data.get("error") or data
            body = error.get("message") if isinstance(error, dict) else error
        v = re.escape(version)
        if isinstance(body, str) and re.fullmatch(
            rf"(?:unsupported Codex Desktop version[: ]+{v}|"
            rf"Codex Desktop version {v} is (?:unsupported|no longer supported))[.]?",
            body.strip(),
            re.I,
        ):
            # Keep the latest diagnostics when the gateway has seen many distinct profiles.
            _desktop_refusals.pop(home, None)
            remember(_desktop_refusals, home, (version, method, time.monotonic()))


def desktop_refused(home):
    with _desktop_lock:
        evidence = _desktop_refusals.get(home)
        if evidence and time.monotonic() - evidence[2] >= VERSION_TTL_SECONDS:
            _desktop_refusals.pop(home)
            return None
    return evidence[0] if evidence and evidence[0] == detect_codex_desktop_version() else None


def codex_desktop_user_agent() -> str:
    sys_name = "Windows" if os.name == "nt" else (platform.system() or "Linux")
    arch = platform.machine() or "x86_64"
    if arch.lower() in ("amd64", "x64"):
        arch = "x86_64"
    return f"Codex Desktop/{detect_codex_desktop_version()} ({sys_name}; {arch})"


# ---------------------------------------------------------------- server clock
# JWT expiry is judged on the SERVER's clock: a laptop whose clock runs ahead would
# otherwise see every freshly rotated token as expired and refresh forever. Every client
# from make_httpx_client records the offset from each response's Date header.

CLOCK_SKEW_MIN_SECONDS = 5.0  # Date has 1 s resolution plus latency: below this, trust the local clock
CLOCK_SKEW_TTL_SECONDS = 6 * 3600.0
_SKEW_LOCK = threading.Lock()
_SKEW: dict[str, Any] = {}


def note_server_date(value: str | None, *, local_now: float | None = None) -> float | None:
    """Record server-minus-local seconds from an HTTP Date header. Returns the offset."""
    if not value:
        return None
    try:
        server = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if server is None or server.tzinfo is None:
        return None
    return note_clock_offset(server.timestamp() - (time.time() if local_now is None else local_now), "date_header")


def _sample_clock() -> float:
    # Linux monotonic time pauses during suspend while the lease keeps running.
    if hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.monotonic()


def note_clock_offset(offset: float, source: str) -> float:
    with _SKEW_LOCK:
        _SKEW.update(offset=float(offset), source=source, at=_sample_clock(), service_at=time.time() + offset)
    return float(offset)


def recent_service_time(max_age: float) -> float | None:
    """Advance a fresh response date without trusting a later change to the local wall clock."""
    with _SKEW_LOCK:
        if _SKEW.get("source") == "date_header":
            age = _sample_clock() - _SKEW["at"]
            if 0 <= age <= max_age:
                return _SKEW["service_at"] + age
    return None


def server_clock_offset() -> float:
    """Seconds to ADD to the local clock to get the server's; 0 when unknown, small or stale."""
    with _SKEW_LOCK:
        return server_clock_offset_unlocked() if _SKEW else 0.0


def clock_skew_report() -> dict[str, Any]:
    """For doctor/status: the measured offset, its source and age, or measured=False."""
    with _SKEW_LOCK:
        if not _SKEW:
            return {"measured": False}
        return {
            "measured": True,
            "clock_skew_s": round(_SKEW["offset"], 1),
            "source": _SKEW["source"],
            "age_s": round(_sample_clock() - _SKEW["at"], 1),
            "applied": bool(server_clock_offset_unlocked()),
        }


def server_clock_offset_unlocked() -> float:
    age = _sample_clock() - _SKEW["at"]
    if age > CLOCK_SKEW_TTL_SECONDS:
        return 0.0
    # Advance the last service sample by elapsed time, including across partial PC clock corrections.
    offset = _SKEW["service_at"] + age - time.time()
    return offset if abs(offset) >= CLOCK_SKEW_MIN_SECONDS else 0.0


def reset_clock_skew() -> None:
    with _SKEW_LOCK:
        _SKEW.clear()


def _note_response_date(response: httpx.Response) -> None:
    note_server_date(response.headers.get("date"))


def _read_windows_tz_key_name() -> str | None:
    if os.name != "nt":
        return None
    try:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "TimeZoneKeyName")
            if isinstance(val, str) and val.strip():
                return val.strip()
    except OSError:
        pass
    return None


def resolve_iana_timezone(*, tz_env: str | None = None, windows_tz_name: str | None = None) -> str | None:
    """Resolve an IANA timezone string cleanly on both POSIX and Windows."""
    raw_tz = (tz_env if tz_env is not None else bridge_env.get("TZ") or "").strip()
    if raw_tz and "/" in raw_tz:
        return raw_tz
    if raw_tz in WINDOWS_TO_IANA_TZ:
        return WINDOWS_TO_IANA_TZ[raw_tz]

    win_name = windows_tz_name if windows_tz_name is not None else _read_windows_tz_key_name()
    if win_name and win_name in WINDOWS_TO_IANA_TZ:
        return WINDOWS_TO_IANA_TZ[win_name]

    now_local = dt.datetime.now().astimezone()
    tzinfo = now_local.tzinfo
    key = getattr(tzinfo, "key", None)
    if isinstance(key, str) and "/" in key:
        return key
    tz_label = now_local.tzname()
    if isinstance(tz_label, str):
        if "/" in tz_label:
            return tz_label
        if tz_label in WINDOWS_TO_IANA_TZ:
            return WINDOWS_TO_IANA_TZ[tz_label]
    if time.tzname and time.tzname[0] in WINDOWS_TO_IANA_TZ:
        return WINDOWS_TO_IANA_TZ[time.tzname[0]]

    # Fallback to Etc/GMT offset only if we have a whole-hour UTC offset; otherwise omit rather than emit invalid IANA.
    offset = now_local.utcoffset()
    if offset is not None:
        total_secs = int(offset.total_seconds())
        if total_secs == 0:
            return "Etc/UTC"
        if total_secs % 3600 == 0:
            hours = total_secs // 3600
            sign = "-" if hours > 0 else "+"
            return f"Etc/GMT{sign}{abs(hours)}"
    return None


def windows_start(pid: int) -> float | None:
    """Capture a creation time while the caller still knows the process identity."""
    import psutil

    try:
        return psutil.Process(pid).create_time()
    except (psutil.Error, OSError):
        return None


def process_ended(pid: int) -> bool:
    """True for a process that has ended and is still listed, until its parent or the last open handle lets it go."""
    if os.name != "nt":
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as stream:
                return stream.read().rpartition(")")[2].split()[0] in ("Z", "X")
        except (OSError, IndexError):
            return False
    import _winapi

    try:
        handle = _winapi.OpenProcess(0x100000, False, pid)  # Only to wait for it.
    except OSError:
        return False
    try:
        return _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_OBJECT_0
    finally:
        _winapi.CloseHandle(handle)


def _windows_children() -> dict[int, list[int]]:
    """Every running process by the PID of its parent (one Toolhelp snapshot; empty when it fails)."""

    class Entry(ctypes.Structure):
        _fields_ = [
            ("size", ctypes.c_uint32),
            ("usage", ctypes.c_uint32),
            ("pid", ctypes.c_uint32),
            ("heap", ctypes.c_size_t),
            ("module", ctypes.c_uint32),
            ("threads", ctypes.c_uint32),
            ("parent", ctypes.c_uint32),
            ("priority", ctypes.c_long),
            ("flags", ctypes.c_uint32),
            ("exe", ctypes.c_wchar * 260),
        ]

    children: dict[int, list[int]] = {}
    k32 = ctypes.WinDLL("kernel32")
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    snapshot = ctypes.c_void_p(k32.CreateToolhelp32Snapshot(2, 0))  # TH32CS_SNAPPROCESS
    if snapshot.value in (None, ctypes.c_void_p(-1).value):
        return children
    try:
        entry = Entry(size=ctypes.sizeof(Entry))
        more = k32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            children.setdefault(entry.parent, []).append(entry.pid)
            more = k32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snapshot)
    return children


class _WindowsTree:
    """One process we own and everything that descends from it.

    Each member is held by an open handle. Windows does not reuse a PID while a handle to its
    process is open, so a younger process whose parent PID is a member's is that member's child,
    also after the member has exited. The caller keeps the root's handle.
    """

    def __init__(self, handle: int, pid: int) -> None:
        self._root = pid
        self._held = {pid: (handle, self._born(handle))}

    @staticmethod
    def _born(handle: int) -> int:
        times = (ctypes.c_uint64 * 4)()
        refs = [ctypes.byref(times, 8 * i) for i in range(4)]
        ok = ctypes.WinDLL("kernel32").GetProcessTimes(ctypes.c_void_p(handle), *refs)
        return times[0] if ok else 0

    @staticmethod
    def _parent(handle: int) -> int:
        info = (ctypes.c_size_t * 6)()  # PROCESS_BASIC_INFORMATION
        query = ctypes.WinDLL("ntdll").NtQueryInformationProcess
        failed = query(ctypes.c_void_p(handle), 0, info, ctypes.sizeof(info), None)
        return 0 if failed else info[5]

    @staticmethod
    def _ended(handle: int, milliseconds: int = 0) -> bool:
        import _winapi

        return _winapi.WaitForSingleObject(handle, milliseconds) == _winapi.WAIT_OBJECT_0

    def grow(self) -> None:
        """Record the descendants that run now."""
        import _winapi

        # The snapshot below shows every child these will ever have.
        ended = [pid for pid, (handle, _) in self._held.items() if self._ended(handle)]
        children = _windows_children()
        queue = list(self._held)
        for parent in queue:
            for pid in children.get(parent, ()):
                if pid in self._held:
                    continue
                try:
                    handle = _winapi.OpenProcess(0x1000 | 0x100000 | 1, False, pid)  # query, synchronize, terminate
                except OSError:
                    continue
                # The PID can have changed hands between the snapshot and the open: ask the handle.
                born = self._born(handle)
                if born > self._held[parent][1] > 0 and self._parent(handle) == parent:
                    self._held[pid] = (handle, born)
                    queue.append(pid)
                else:
                    _winapi.CloseHandle(handle)
        for pid in ended:
            if pid != self._root:
                _winapi.CloseHandle(self._held.pop(pid)[0])

    def stop(self) -> set[int]:
        """End every member, the root first. Return the PIDs that this call ended."""
        import _winapi

        stopped: set[int] = set()
        for _ in range(5):  # A member can start another one before its turn comes.
            self.grow()
            live = [(pid, handle) for pid, (handle, _) in self._held.items() if not self._ended(handle)]
            if not live:
                break
            for _pid, handle in live:
                try:
                    _winapi.TerminateProcess(handle, 1)
                except OSError:
                    pass  # It is exiting already, or it refuses.
            stopped.update(pid for pid, handle in live if self._ended(handle, 1000))
        return stopped

    def close(self) -> None:
        import _winapi

        for pid, (handle, _) in self._held.items():
            if pid != self._root:
                _winapi.CloseHandle(handle)
        self._held.clear()


def _stop_windows_tree(handle: int, pid: int) -> set[int]:
    tree = _WindowsTree(handle, pid)
    try:
        return tree.stop()
    finally:
        tree.close()


def _stop_recorded_windows_tree(pid: int, started: float) -> set[int]:
    import _winapi

    import psutil

    try:
        handle = _winapi.OpenProcess(0x1000 | 0x100000 | 1, False, pid)  # query, synchronize, terminate
    except OSError:
        return set()
    try:
        # The open handle pins the PID, so this reads the process that would be stopped.
        if psutil.Process(pid).create_time() != started:
            return set()
        return _stop_windows_tree(handle, pid)
    except (psutil.Error, OSError):
        return set()  # Already gone or inaccessible.
    finally:
        _winapi.CloseHandle(handle)


@contextlib.contextmanager
def _owned_windows_child(proc: subprocess.Popen) -> Iterator[None]:
    """Resume a child that was created suspended, and end everything it started when the block ends.

    A job does both. Where Windows refuses the job, a thread records the descendants while the
    processes between them and the child still run.
    """
    from .exec_wrapper import _Win32JobGuard

    guard = _Win32JobGuard()
    handle = ctypes.c_void_p(int(proc._handle))  # type: ignore[attr-defined]
    in_job = guard._handle and guard._k32.AssignProcessToJobObject(ctypes.c_void_p(guard._handle), handle)
    tree = None if in_job else _WindowsTree(int(proc._handle), proc.pid)  # type: ignore[attr-defined]
    done = threading.Event()

    def record(tree: _WindowsTree) -> None:
        while not done.wait(0.1):
            tree.grow()

    recorder = threading.Thread(target=record, args=(tree,), daemon=True) if tree else None
    try:
        if ctypes.WinDLL("ntdll").NtResumeProcess(handle) != 0:
            proc.kill()
            proc.wait()
            raise OSError("The suspended child could not be started.")
        if recorder:
            recorder.start()
        yield
    finally:
        done.set()
        if tree and recorder:
            if recorder.ident:
                recorder.join()
            tree.stop()
            tree.close()
        guard.close()


def terminate_process_tree(
    target: int | subprocess.Popen, *, grace_seconds: float = 1.0, started: float | None = None
) -> set[int]:
    """End an owned child or a process whose creation time was recorded, with its descendants.

    Return the PIDs it stopped. Empty means that nothing was: the target had gone, or it is not
    the recorded process. On POSIX the answer names the signalled target alone.

    POSIX retains its process-group grace period. On Windows the caller tries
    its graceful channel first, then supplies a Popen (which pins the PID) or
    the creation time captured when identifying a process outside this call. A Popen whose process
    has exited still identifies the descendants to stop.
    """
    pid = target if isinstance(target, int) else target.pid
    if pid <= 0:
        return set()
    if os.name == "nt":
        if not isinstance(target, int):
            return _stop_windows_tree(int(target._handle), pid)  # type: ignore[attr-defined]
        return set() if started is None else _stop_recorded_windows_tree(pid, started)
    killpg = getattr(os, "killpg", None)
    getpgid = getattr(os, "getpgid", None)
    getpgrp = getattr(os, "getpgrp", None)
    use_group = False
    pgid = pid
    if callable(killpg) and callable(getpgid) and callable(getpgrp):
        try:
            pgid = int(getpgid(pid))
            use_group = pgid == pid and pgid != int(getpgrp())
        except OSError:
            use_group = False

    def _sig(sig: int) -> bool:
        try:
            if use_group and callable(killpg):
                killpg(pgid, sig)
            else:
                os.kill(pid, sig)
        except OSError:
            return False
        return True

    if not _sig(signal.SIGTERM):
        return set()
    deadline = time.monotonic() + max(0.0, grace_seconds)
    while time.monotonic() < deadline:
        if _exited(pid) or not _sig(0):
            return {pid}
        time.sleep(0.05)
    _sig(getattr(signal, "SIGKILL", signal.SIGTERM))
    return {pid}


def _exited(pid: int) -> bool:
    """True when our child `pid` has exited (a zombie), WITHOUT reaping it: its Popen owner
    still collects the status. False for a live process or one that is not our child."""
    waitid = getattr(os, "waitid", None)
    if waitid is None:
        return False
    try:
        info = waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except (ChildProcessError, OSError):
        return False
    return info is not None


def codex_child_env(*, windows: bool | None = None) -> dict[str, str]:
    """Prepare a new CLI process without inheriting its parent's packaged Core identity.

    Keep permission profiles and sandbox choices intact. The registered Core markers
    describe the original process, not an independently launched CLI executable.
    """
    env = dict(bridge_env.copy())
    if windows is None:
        windows = os.name == "nt"
    if windows:
        env.pop("CODEX_WINDOWS_REGISTERED_CORE", None)
        env.pop("CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY", None)
    return env


def run_subprocess_tree_safe(
    args: list[str],
    *,
    input_text: str | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess and clean up its process tree: on timeout, and on Windows also after a normal exit."""
    popen_kwargs: dict[str, object] = {}
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    else:
        # Suspended (0x4): owned before it can start or exit. A caller without a console gets no window for it.
        popen_kwargs["creationflags"] = NO_WINDOW | 0x4
    proc: subprocess.Popen[str] = subprocess.Popen(
        args,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        **popen_kwargs,  # type: ignore[arg-type]
    )
    try:
        with _owned_windows_child(proc) if os.name == "nt" else contextlib.nullcontext():
            stdout, stderr = proc.communicate(input=input_text, timeout=timeout)
        return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
    except subprocess.TimeoutExpired:
        terminate_process_tree(proc)
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.communicate(timeout=2)
        except Exception:
            pass
        raise
