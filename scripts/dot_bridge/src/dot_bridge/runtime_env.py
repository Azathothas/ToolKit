# SPDX-License-Identifier: 0BSD
"""Runtime helpers: HTTP/2 client factory, version detection, Windows IANA TZ, and process cleanup.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import datetime as dt
import os
import platform
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

import httpx

DEFAULT_CODEX_CLI_VERSION = "0.177.3"
DEFAULT_CODEX_DESKTOP_VERSION = "26.1209.2770.0"

_SEMVER_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:\.\d+)?)\b")
_CACHE_LOCK = threading.Lock()
_CACHED_CLI_VERSION: str | None = None
_CACHED_DESKTOP_VERSION: str | None = None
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
    global _CACHED_CLI_VERSION, _CACHED_DESKTOP_VERSION, _H2_AVAILABLE
    with _CACHE_LOCK:
        _CACHED_CLI_VERSION = None
        _CACHED_DESKTOP_VERSION = None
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
    """Build an httpx.Client enabling HTTP/2 by default when `h2` is installed."""
    use_h2 = is_http2_available() if http2 is None else (http2 and is_http2_available())
    return httpx.Client(timeout=timeout, follow_redirects=follow_redirects, http2=use_h2)


def detect_codex_cli_version(*, codex_bin: str | None = None) -> str:
    """Detect installed `codex` CLI version once (cached), falling back cleanly."""
    global _CACHED_CLI_VERSION
    env_override = (os.environ.get("DOT_BRIDGE_CODEX_CLI_VERSION") or "").strip()
    if env_override and _SEMVER_RE.fullmatch(env_override):
        return env_override
    with _CACHE_LOCK:
        if _CACHED_CLI_VERSION is not None:
            return _CACHED_CLI_VERSION
    detected = DEFAULT_CODEX_CLI_VERSION
    exe = codex_bin or shutil.which("codex")
    if exe:
        try:
            res = run_subprocess_tree_safe([exe, "--version"], timeout=3.0)
            out = (res.stdout or "") + " " + (res.stderr or "")
            m = _SEMVER_RE.search(out)
            if m:
                detected = m.group(1)
        except Exception:
            pass
    with _CACHE_LOCK:
        _CACHED_CLI_VERSION = detected
    return detected


def _scan_hkcu_codex_packages() -> list[tuple[tuple[int, ...], str, Path | None]]:
    """Read HKCU AppModel Repository Packages for OpenAI.Codex_* (works without admin ACL on WindowsApps)."""
    if os.name != "nt":
        return []
    found: list[tuple[tuple[int, ...], str, Path | None]] = []
    try:
        import winreg  # type: ignore[import-not-found]

        reg_path = (
            r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
        )
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as root:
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
                    pass
                found.append((tuple(int(p) for p in ver_str.split(".")), ver_str, pkg_root))
    except OSError:
        pass
    found.sort(key=lambda item: item[0])
    return found


def detect_codex_desktop_version(*, windows_apps_dir: Path | None = None) -> str:
    """Detect installed OpenAI.Codex MSIX desktop version once (cached), falling back cleanly."""
    global _CACHED_DESKTOP_VERSION
    env_override = (os.environ.get("DOT_BRIDGE_CODEX_DESKTOP_VERSION") or "").strip()
    if env_override and _SEMVER_RE.fullmatch(env_override):
        return env_override
    with _CACHE_LOCK:
        if _CACHED_DESKTOP_VERSION is not None:
            return _CACHED_DESKTOP_VERSION

    detected = DEFAULT_CODEX_DESKTOP_VERSION
    # Tier 1: HKCU AppModel registry (readable by standard non-admin Windows users).
    if windows_apps_dir is None:
        hkcu_pkgs = _scan_hkcu_codex_packages()
        if hkcu_pkgs:
            detected = hkcu_pkgs[-1][1]
            with _CACHE_LOCK:
                _CACHED_DESKTOP_VERSION = detected
            return detected

    # Tier 2: Direct WindowsApps directory scan (when caller supplies dir or user has read ACL).
    candidates_dir = windows_apps_dir
    if candidates_dir is None and os.name == "nt":
        prog_files = os.environ.get("PROGRAMFILES")
        if prog_files:
            candidates_dir = Path(prog_files) / "WindowsApps"
    if candidates_dir is not None and candidates_dir.is_dir():
        versions: list[tuple[tuple[int, ...], str]] = []
        try:
            for entry in os.scandir(candidates_dir):
                name = entry.name
                if not name.startswith("OpenAI.Codex_"):
                    continue
                parts = name.split("_")
                if len(parts) >= 2 and _SEMVER_RE.fullmatch(parts[1]):
                    ver_str = parts[1]
                    versions.append((tuple(int(p) for p in ver_str.split(".")), ver_str))
        except OSError:
            pass
        if versions:
            versions.sort()
            detected = versions[-1][1]

    with _CACHE_LOCK:
        _CACHED_DESKTOP_VERSION = detected
    return detected


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return str(a).casefold() == str(b).casefold()


def find_codex_binary(
    *,
    explicit: str | None = None,
    avoid_paths: set[Path] | None = None,
    reject_batch_shims: bool = False,
) -> str | None:
    """Multi-tier real `codex` binary discovery with self-recursion guard for wrapper mode."""
    avoid: list[Path] = list(avoid_paths or ())
    wrapper_env = (os.environ.get("CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH") or "").strip()
    if wrapper_env:
        avoid.append(Path(wrapper_env))

    def _acceptable(candidate: Path) -> bool:
        if not candidate.is_file():
            return False
        if reject_batch_shims and os.name == "nt" and candidate.suffix.lower() in (".cmd", ".bat"):
            return False
        return not any(_same_path(candidate, bad) for bad in avoid)

    # Tier 1: Explicit argument or DOT_BRIDGE_CODEX_BIN / DOT_RECORDER_CODEX.
    for raw in (
        explicit,
        os.environ.get("DOT_BRIDGE_CODEX_BIN"),
        os.environ.get("DOT_RECORDER_CODEX"),
    ):
        if raw and raw.strip():
            p = Path(raw.strip()).expanduser()
            if _acceptable(p):
                return str(p)

    # Tier 2: Desktop Electron resources directory.
    res_dir = (os.environ.get("CODEX_ELECTRON_RESOURCES_PATH") or "").strip()
    if res_dir:
        base = Path(res_dir)
        for name in ("codex.exe", "codex"):
            p = base / name
            if _acceptable(p):
                return str(p)

    # Tier 3: HKCU MSIX package resources on Windows.
    if os.name == "nt":
        for _ver_tuple, _ver_str, pkg_root in reversed(_scan_hkcu_codex_packages()):
            if pkg_root is None:
                continue
            for rel in (
                Path("app") / "resources" / "codex.exe",
                Path("resources") / "codex.exe",
                Path("codex.exe"),
            ):
                p = pkg_root / rel
                if _acceptable(p):
                    return str(p)

    # Tier 4: Scan PATH entries skipping wrapper/avoid paths.
    names = ("codex.exe", "codex.cmd", "codex") if os.name == "nt" else ("codex",)
    path_env = os.environ.get("PATH") or ""
    for directory in path_env.split(os.pathsep):
        if not directory.strip():
            continue
        dpath = Path(directory.strip())
        for name in names:
            p = dpath / name
            if _acceptable(p):
                return str(p)

    return None


def codex_cli_user_agent() -> str:
    return f"codex_cli_rs/{detect_codex_cli_version()}"


def codex_desktop_user_agent() -> str:
    sys_name = "Windows" if os.name == "nt" else (platform.system() or "Linux")
    arch = platform.machine() or "x86_64"
    if arch.lower() in ("amd64", "x64"):
        arch = "x86_64"
    return f"Codex Desktop/{detect_codex_desktop_version()} ({sys_name}; {arch})"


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
    raw_tz = (tz_env if tz_env is not None else os.environ.get("TZ") or "").strip()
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


def terminate_process_tree(pid: int) -> None:
    """Best-effort process-tree termination on Windows (taskkill /T /F) and POSIX (killpg)."""
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        return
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

    def _sig(sig: int) -> None:
        try:
            if use_group and callable(killpg):
                killpg(pgid, sig)
            else:
                os.kill(pid, sig)
        except OSError:
            pass

    _sig(signal.SIGTERM)
    time.sleep(0.05)
    _sig(getattr(signal, "SIGKILL", signal.SIGTERM))


def run_subprocess_tree_safe(
    args: list[str],
    *,
    input_text: str | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess with full process-tree cleanup on timeout (Windows & POSIX)."""
    popen_kwargs: dict[str, object] = {}
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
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
        stdout, stderr = proc.communicate(input=input_text, timeout=timeout)
        return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
    except subprocess.TimeoutExpired:
        terminate_process_tree(proc.pid)
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.communicate(timeout=2)
        except Exception:
            pass
        raise
