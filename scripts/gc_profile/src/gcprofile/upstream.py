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

from .config import Profile, ensure_profile_layout, profile_dir, profile_home
from .keyring_backend import PROFILE_DIR_ENV

# Variables from an outer Google tool that would hand the child other
# credentials or another keyring. The official CLI's own tuning knobs
# (COLAB_CLI_REQUEST_TIMEOUT, _ASSIGN_RETRIES, _RETRY_BACKOFF) pass through.
SCRUB = ("GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_CONFIG", "PYTHON_KEYRING_BACKEND", "KEYRING_PROPERTY_",
         "COLAB_CLI_PUBLIC_API", "GC_PROFILE_DIR")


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
    # `--auth=adc` inside a profile must read that profile's gcloud config,
    # never the real user's (APPDATA on Windows is otherwise shared).
    env["CLOUDSDK_CONFIG"] = str(profile_home(profile.name) / ".gcloud")
    # 0.8.x allocates through the tunnel API; keep every profile on it until
    # the pin moves to 1.0 (public API + quota project, google-colab-cli#289).
    env["COLAB_CLI_PUBLIC_API"] = "0"
    # Never import from the current directory: the official CLI's ssh re-runs `python -m colab_cli.cli` as
    # its ProxyCommand, from wherever ssh was started, and -m puts that directory first on sys.path.
    env["PYTHONSAFEPATH"] = "1"
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if profile.quota_project:
        env["GOOGLE_CLOUD_QUOTA_PROJECT"] = profile.quota_project
    return env


def colab_command(*args: str) -> list[str]:
    # -P: a module planted in the current directory is never imported (profile_env sets PYTHONSAFEPATH too).
    return [sys.executable, "-P", "-m", "colab_cli.cli", *args]


def _console_attached() -> bool:
    """This process has a console (Windows; elsewhere always True: nothing to work around)."""
    if os.name != "nt":
        return True
    import ctypes

    return bool(ctypes.windll.kernel32.GetConsoleCP())


def child_io() -> dict:
    """Popen arguments that hand this process's own stdin/stdout/stderr to a child, also without a console.

    A Windows process with no console at all (started detached, as from a background job of a console-less
    shell, Task Scheduler or an agent) that starts a console program without naming its standard handles
    gets it a brand-new console, and the child's stdin/stdout/stderr are that console, not the files or
    pipes this process was given: its output (the official CLI's, and ssh's under it) never reaches the
    caller. So, without a console, the handles are named explicitly and the child gets a windowless one
    (CREATE_NO_WINDOW), which the official CLI's own children (ssh) share, inheriting those handles. With
    a console nothing changes: the child shares it and inherits the handles anyway.
    """
    if _console_attached():
        return {}
    kwargs: dict = {"creationflags": subprocess.CREATE_NO_WINDOW}
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, name)
        try:
            fd = stream.fileno() if stream is not None else -1
            if fd < 0:
                raise OSError
            import msvcrt

            msvcrt.get_osfhandle(fd)  # an fd with no handle behind it (pythonw) raises
            kwargs[name] = fd
        except (OSError, ValueError, AttributeError):
            kwargs[name] = subprocess.DEVNULL
    return kwargs


BLOCKED = {"update": "uv.lock pins the official CLI; upgrade gc_profile instead (git pull; uv sync --frozen)."}


def exec_passthrough(profile: Profile, args: list[str]) -> int:
    """Hand the terminal to the official CLI and return its exit code."""
    from .errors import GcError

    for word in args[:1]:
        if word in BLOCKED:
            raise GcError("blocked_command", f"`colab {word}` is disabled inside gc_profile.", hint=BLOCKED[word],
                          exit_code=2)
    try:
        return subprocess.call(colab_command(*args), env=profile_env(profile), **child_io())
    except KeyboardInterrupt:
        return 130


def run_teeing_stderr(profile: Profile, args: list[str], env: dict[str, str] | None = None) -> tuple[int, str]:
    """Run the official CLI non-interactively: stdout passes through, stderr is shown and kept.

    For `colab new`, whose stderr says why an allocation failed (e.g.
    "Backend returned HTTP 503"): gc_profile reads it to honour the throttle.
    """
    process = subprocess.Popen(colab_command(*args), env={**profile_env(profile), **(env or {})},
                               **{**child_io(), "stderr": subprocess.PIPE})
    kept = []
    try:
        for raw in iter(process.stderr.readline, b""):
            line = raw.decode("utf-8", "replace")
            kept.append(line)
            sys.stderr.write(line)
            sys.stderr.flush()
        return process.wait(), "".join(kept)
    except KeyboardInterrupt:
        process.wait()
        return 130, "".join(kept)
