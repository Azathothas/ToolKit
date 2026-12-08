"""Run the official `colab` CLI inside one profile's isolated home.

The official CLI resolves `~` for its sessions, settings, history and log,
and keeps its token in one global keyring slot. For a profile we point `~`
(USERPROFILE/HOME) at the profile's home and the keyring at the profile's
sealed secrets, so every account has its own sessions and grant, and the
real ~/.config/colab-cli is never touched.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from .config import Profile, ensure_profile_layout, profile_dir, profile_home
from .keyring_backend import PROFILE_DIR_ENV

# Variables from an outer Colab/Google tool that would redirect the child.
SCRUB = ("GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_CONFIG", "PYTHON_KEYRING_BACKEND", "KEYRING_PROPERTY_",
         "COLAB_CLI_", "GC_PROFILE_DIR")


def profile_env(profile: Profile, base: dict | None = None) -> dict[str, str]:
    ensure_profile_layout(profile.name)
    env = dict(os.environ if base is None else base)
    for key in list(env):
        if any(key == s or (s.endswith("_") and key.startswith(s)) for s in SCRUB):
            del env[key]
    home = str(profile_home(profile.name))
    env["HOME"] = home
    env["USERPROFILE"] = home
    if os.name == "nt":
        drive, tail = os.path.splitdrive(home)
        env["HOMEDRIVE"] = drive
        env["HOMEPATH"] = tail
    env["PYTHON_KEYRING_BACKEND"] = "gcprofile.keyring_backend.ProfileKeyring"
    env[PROFILE_DIR_ENV] = str(profile_dir(profile.name))
    env["GC_PROFILE"] = profile.name
    # The pinned CLI talks to the tunnel API; 1.0 moves to the public API with
    # a quota project, which gc_profile opts into per profile.
    env["COLAB_CLI_PUBLIC_API"] = "0"
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if profile.quota_project:
        env["GOOGLE_CLOUD_QUOTA_PROJECT"] = profile.quota_project
    return env


def colab_command(*args: str) -> list[str]:
    return [sys.executable, "-m", "colab_cli.cli", *args]


def run(profile: Profile, args: list[str], *, capture: bool = False, input_text: str | None = None,
        timeout: float | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        colab_command(*args), env=profile_env(profile), cwd=str(cwd) if cwd else None,
        capture_output=capture, text=capture or input_text is not None, input=input_text,
        encoding="utf-8" if (capture or input_text is not None) else None,
        errors="replace" if (capture or input_text is not None) else None,
        timeout=timeout,
    )


def exec_passthrough(profile: Profile, args: list[str]) -> int:
    """Hand the terminal to the official CLI and return its exit code."""
    try:
        return subprocess.call(colab_command(*args), env=profile_env(profile))
    except KeyboardInterrupt:
        return 130
