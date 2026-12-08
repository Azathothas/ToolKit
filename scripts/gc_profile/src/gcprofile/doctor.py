"""`gc_profile doctor`: what works on this host, what is signed in, what is left open."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys

from . import CONFIG_SCHEMA, __version__
from .config import Config, config_path, data_dir
from .errors import GcError
from .output import Output


def _check(name: str, ok: bool | None, detail: str, *, fix: str | None = None, level: str = "error") -> dict:
    state = "ok" if ok else ("info" if ok is None else level)
    entry = {"check": name, "state": state, "detail": detail}
    if fix and not ok:
        entry["fix"] = fix
    return entry


def _ssh_flavor(path: str) -> str:
    folder = os.path.dirname(path)
    if any(os.path.exists(os.path.join(folder, dll)) for dll in ("msys-2.0.dll", "cygwin1.dll")):
        return "msys"
    return "native"


def run(args, out: Output):
    from importlib.metadata import version

    checks: list[dict] = []
    checks.append(_check("gc_profile", True, f"{__version__} (config schema {CONFIG_SCHEMA})"))
    checks.append(_check("python", sys.version_info >= (3, 12), f"{platform.python_version()} at {sys.executable}",
                         fix="Run through the launcher so uv provides Python 3.12+."))
    try:
        checks.append(_check("google-colab-cli", True, version("google-colab-cli")))
    except Exception as error:  # metadata missing means a broken environment
        checks.append(_check("google-colab-cli", False, str(error), fix="uv sync --frozen"))
    checks.append(_check("platform", True, f"{platform.system()} {platform.release()} ({platform.machine()})"))
    uv = shutil.which("uv")
    checks.append(_check("uv", bool(uv), uv or "not on PATH", level="warn",
                         fix="Install uv (https://docs.astral.sh/uv/) to use the launchers."))

    ssh = shutil.which("ssh")
    keygen = shutil.which("ssh-keygen")
    if ssh:
        try:
            from .fsutil import no_window

            banner = subprocess.run([ssh, "-V"], capture_output=True, text=True, timeout=10,
                                    stdin=subprocess.DEVNULL, creationflags=no_window()).stderr.strip()
        except (OSError, subprocess.TimeoutExpired):
            banner = "?"
        checks.append(_check("ssh", True, f"{banner} [{_ssh_flavor(ssh)}] {ssh}"))
    else:
        checks.append(_check("ssh", False, "no ssh client on PATH", level="warn",
                             fix="Install the OpenSSH client; gc_profile sh/exec work without it."))
    checks.append(_check("ssh-keygen", bool(keygen), keygen or "not on PATH", level="warn"))
    tailscale = shutil.which("tailscale")
    checks.append(_check("tailscale (local)", True if tailscale else None, tailscale or "not installed (only needed for the tailscale fallback)"))

    try:
        config = Config.load()
        checks.append(_check("profiles file", True, f"{config_path()} ({len(config.profiles)} profiles, default {config.default})"))
    except GcError as error:
        checks.append(_check("profiles file", False, error.message, fix=error.hint))
        config = None

    if config is not None:
        from .cli import _account, _signed_in

        for profile in config.all_profiles():
            signed = _signed_in(profile.name)
            account = _account(profile.name) or {}
            label = f"profile {profile.name}"
            if not signed:
                checks.append(_check(label, False, "not signed in", level="warn",
                                     fix=f"gc_profile -p {profile.name} login"))
                continue
            detail = f"signed in as {account.get('email')} since {account.get('signedInAt')}"
            mismatch = profile.email and account.get("email") and profile.email.casefold() != account["email"].casefold()
            checks.append(_check(label, not mismatch, detail + (" (EMAIL MISMATCH)" if mismatch else "")))
            if not getattr(args, "offline", False):
                checks.append(_online(profile))

    from . import keepalive, ledger

    open_items = ledger.open_items()
    runtimes = [i for i in open_items if i["event"] == "runtime.create"]
    checks.append(_check("ledger", not runtimes,
                         f"{len(runtimes)} runtime(s) created and not recorded as released" if runtimes
                         else f"nothing left open ({data_dir() / 'ledger.jsonl'})",
                         level="warn", fix="gc_profile ps --all  (closes what is gone), then gc_profile down ENDPOINT"))
    if config is not None:
        for profile in config.all_profiles():
            for status in keepalive.all_status(profile):
                if status.get("state") == "dead":
                    checks.append(_check(f"keepalive {profile.name}/{status['name']}", False,
                                         "supervisor died", level="warn",
                                         fix=f"gc_profile -p {profile.name} keepalive start {status['name']}"))

    failed = [c for c in checks if c["state"] == "error"]

    def human(d):
        marks = {"ok": "[ ok ]", "warn": "[warn]", "error": "[FAIL]", "info": "[info]"}
        for c in d["checks"]:
            print(f"{marks[c['state']]} {c['check']}: {c['detail']}")
            if c.get("fix"):
                print(f"       fix: {c['fix']}")

    out.result({"checks": checks, "failed": len(failed)}, human)
    return 1 if failed else 0


def _online(profile) -> dict:
    from . import oauth
    from .colab import ColabApi

    label = f"colab {profile.name}"
    try:
        with ColabApi(oauth.load_credentials(profile)) as api:
            info = api.ccu_info()
        return _check(label, True, f"balance {info.get('currentBalance')} CU, rate {info.get('consumptionRateHourly')} CU/h, "
                                   f"{info.get('assignmentsCount')} runtime(s)")
    except GcError as error:
        return _check(label, False, error.message, fix=error.hint)
