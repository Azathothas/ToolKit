"""`gc_profile doctor`: what works on this host and at Colab, per capability.

Each Colab capability gc_profile relies on is probed separately, so a change
on Google's side shows up as one named failure instead of a vague error
later: the tunnel listing, the meter, the keep-alive route, the public API
(with Google's ErrorInfo reason), the upstream symbols gc_profile uses, the
OAuth client, upstream release notices, and anything left open.
"""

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

NOTICES_URL = "https://raw.githubusercontent.com/googlecolab/google-colab-cli/refs/tags/notices/notices.json"
PYPI_URL = "https://pypi.org/pypi/google-colab-cli/json"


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


def _host_checks() -> list[dict]:
    from .compat import upstream_version, using_own_client

    checks = [_check("gc_profile", True, f"{__version__} (config schema {CONFIG_SCHEMA})"),
              _check("python", sys.version_info >= (3, 12), f"{platform.python_version()} at {sys.executable}",
                     fix="Run through the launcher so uv provides Python 3.12+."),
              _check("platform", True, f"{platform.system()} {platform.release()} ({platform.machine()})")]
    pinned = upstream_version()
    checks.append(_check("google-colab-cli", bool(pinned), pinned or "not installed", fix="uv sync --frozen"))
    checks.append(_contract_check())
    checks.append(_lock_check())
    checks.append(_check("oauth client", True, "own client (GC_PROFILE_OAUTH_CLIENT)" if using_own_client()
                         else "the official CLI's bundled client"))
    uv, where = find_uv()
    checks.append(_check("uv", bool(uv), (uv + ("" if where == "PATH" else " (not on PATH; the sh launcher finds it "
                                                "there)")) if uv else
                         "not on PATH, $XDG_BIN_HOME, ~/.local/bin or ~/.cargo/bin", level="warn",
                         fix="Install uv (https://docs.astral.sh/uv/) to use the launchers."))
    linger = _logout_check()
    if linger is not None:
        checks.append(linger)
    ssh = shutil.which("ssh")
    if ssh:
        from .fsutil import no_window

        try:
            banner = subprocess.run([ssh, "-V"], capture_output=True, text=True, timeout=10,
                                    stdin=subprocess.DEVNULL, creationflags=no_window()).stderr.strip()
        except (OSError, subprocess.TimeoutExpired):
            banner = "?"
        checks.append(_check("ssh", True, f"{banner} [{_ssh_flavor(ssh)}] {ssh}"))
    else:
        checks.append(_check("ssh", False, "no ssh client on PATH", level="warn",
                             fix="Install the OpenSSH client; gc_profile sh/exec work without it."))
    keygen = shutil.which("ssh-keygen")
    checks.append(_check("ssh-keygen", bool(keygen), keygen or "not on PATH", level="warn"))
    tailscale = shutil.which("tailscale")
    checks.append(_check("tailscale (local)", True if tailscale else None,
                         tailscale or "not installed (only needed for the tailscale fallback)"))
    return checks


def find_uv() -> tuple[str | None, str | None]:
    """uv as the sh launcher finds it: on PATH, else $XDG_BIN_HOME, ~/.local/bin, ~/.cargo/bin (where its
    installer puts it). (path, "PATH" or "fallback"), or (None, None)."""
    found = shutil.which("uv")
    if found:
        return found, "PATH"
    folders = [os.environ.get("XDG_BIN_HOME")] if os.environ.get("XDG_BIN_HOME") else []
    home = os.environ.get("HOME") or os.path.expanduser("~")
    folders += [os.path.join(home, ".local", "bin"), os.path.join(home, ".cargo", "bin")]
    names = ("uv.exe", "uv") if os.name == "nt" else ("uv",)
    for folder in folders:
        for name in names:
            candidate = os.path.join(folder, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate, "fallback"
    return None, None


def _logout_check() -> dict | None:
    """Linux with systemd: whether keep-alive supervisors outlive a logout (spawn.py chooses their home)."""
    if platform.system() != "Linux" or not shutil.which("systemd-run"):
        return None
    from .spawn import logind_state

    state = logind_state()
    if state["linger"]:
        return _check("logout", True, "lingering is on: supervisors start in a systemd user scope and outlive "
                      "every logout")
    if state["killUserProcesses"]:
        return _check("logout", False, "lingering is off and logind has KillUserProcesses=yes: supervisors end "
                      "at your last logout (a systemd user scope lasts only while you are logged in somewhere)",
                      level="warn", fix='loginctl enable-linger "$USER"')
    return _check("logout", False, "lingering is " + ("off" if state["linger"] is False else "unknown")
                  + ": supervisors survive logout via setsid unless KillUserProcesses=yes (it is no here); a "
                  "reboot still ends them", level="warn", fix='loginctl enable-linger "$USER" (supervisors then '
                  "start in a systemd user scope)")


def _store_check(profile) -> dict | None:
    """What doctor says about a profile's session files: where they come from, and what is left around them."""
    from .runtimes import _store

    try:
        found = _store(profile).diagnose()
    except GcError as error:
        return _check(f"session store {profile.name}", False, error.message, level="warn", fix=error.hint)
    journals = found["journals"]
    detail = (f"source {found['source']}, generation {found['generation']}, {found['tombstones']} released "
              f"endpoint(s) remembered, {journals['live']} pass-through(s) running")
    problems = []
    if journals["stale"]:
        problems.append(f"{journals['stale']} journal(s) of pass-throughs whose processes are gone (they still "
                        "witness the official CLI's removals until the next session write merges and removes them)")
    if found["pendingBase"]:
        problems.append("a session write stopped between its steps (base pending): the next write finishes it")
    if found["backupBeside"]:
        problems.append("sessions.json.bak (an older gc_profile's, with tokens) lies beside sessions.gc.json: it "
                        "is never read, and the next session write removes it")
    if not problems:
        return _check(f"session store {profile.name}", True, detail)
    return _check(f"session store {profile.name}", False, detail + "; " + "; ".join(problems), level="warn",
                  fix=f"any session write settles it (up, down, gc_profile -p {profile.name} colab -- sessions)")


def _lock_check() -> dict:
    """The installed packages are uv.lock's: a process started without a launcher (a logon task running the
    checkout's pythonw.exe) gets no `uv sync`, and new source on old packages fails at import."""
    from .envcheck import lock_mismatches

    problems = lock_mismatches()
    if problems is None:
        return _check("packages", None, "no uv.lock beside this copy (an installed copy): nothing to compare")
    return _check("packages", not problems, "; ".join(problems) or "the installed packages are uv.lock's",
                  level="warn", fix="uv sync --frozen in the checkout (any launcher syncs before it runs).")


def _contract_check() -> dict:
    """The upstream internals gc_profile drives still exist with the expected shape."""
    from .compat import contract_problems

    problems = contract_problems()
    return _check("upstream contract", not problems, "; ".join(problems) or "every internal gc_profile uses is present",
                  fix="The pinned google-colab-cli changed under gc_profile; see compat.py's pin-bump procedure.")


def _upstream_news() -> list[dict]:
    """Latest upstream release and any version-gated notice (how Google would announce a turndown)."""
    import requests
    from packaging.specifiers import InvalidSpecifier, SpecifierSet

    from .compat import upstream_version

    checks = []
    pinned = upstream_version() or "0"
    try:
        latest = requests.get(PYPI_URL, timeout=(5, 10)).json()["info"]["version"]
        checks.append(_check("upstream release", latest == pinned,
                             f"pinned {pinned}, latest on PyPI {latest}", level="warn",
                             fix="Read the release notes; bump with the procedure in compat.py."))
    except Exception as error:  # noqa: BLE001
        checks.append(_check("upstream release", None, f"PyPI not reachable ({type(error).__name__})"))
    try:
        notices = requests.get(NOTICES_URL, timeout=(5, 10)).json()
        matching = []
        for notice in notices if isinstance(notices, list) else notices.get("notices", []):
            try:
                if pinned in SpecifierSet(str(notice.get("affects", ""))):
                    matching.append(str(notice.get("message", ""))[:200])
            except InvalidSpecifier:
                continue
        checks.append(_check("upstream notices", not matching,
                             "; ".join(matching) or f"none for {pinned}", level="warn",
                             fix="Google posted a notice for this version; read it."))
    except Exception as error:  # noqa: BLE001
        checks.append(_check("upstream notices", None, f"not reachable ({type(error).__name__})"))
    return checks


def _profile_checks(profile, *, online: bool, probe_keepalive: bool = False) -> list[dict]:
    from . import oauth, throttle
    from .cli import _account, _signed_in

    from .config import sessions_path
    from .runtimes import sessions_readable

    label = f"profile {profile.name}"
    sessions = []
    if not sessions_readable(profile):
        sessions.append(_check(f"sessions {profile.name}", False,
                               f"{sessions_path(profile.name)} (and gc_profile's copy of it) does not parse: local names are "
                               "unknown and no session can be written", level="warn",
                               fix=f"fix or remove the file, then gc_profile -p {profile.name} ps --repair"))
    store = _store_check(profile)
    if store is not None:
        sessions.append(store)
    if not _signed_in(profile.name):
        return sessions + [_check(label, False, "not signed in", level="warn", fix=f"gc_profile -p {profile.name} login")]
    account = _account(profile.name) or {}
    mismatch = profile.email and account.get("email") and profile.email.casefold() != account["email"].casefold()
    checks = sessions + [_check(label, not mismatch, f"signed in as {account.get('email')} since "
                                f"{account.get('signedInAt')}" + (" (EMAIL MISMATCH)" if mismatch else ""))]
    state = throttle.state(profile)
    checks.append(_check(f"assign budget {profile.name}", not state["retryAfterSeconds"],
                         f"{state['recentAssigns']}/{state['budget']} assigns in {state['windowMinutes']} min"
                         + (f", cooling down until {state['cooldownUntil']}" if state["cooldownUntil"] else ""),
                         level="warn", fix=f"wait {state['retryAfterSeconds']}s or use another profile"))
    from .colab import configured_backend

    try:
        backend = configured_backend(profile)
    except GcError as error:
        checks.append(_check(f"backend {profile.name}", False, error.message))
    else:
        if backend != "tunnel":
            checks.append(_check(f"backend {profile.name}", False,
                                 f"{backend}: the public backend is unverified (never observed assigning or "
                                 "releasing; no meter, no keep-alive route)", level="warn",
                                 fix=f"gc_profile set {profile.name} --backend tunnel while the tunnel works"))
    if not online:
        return checks
    try:
        credentials = oauth.load_credentials(profile)
    except GcError as error:
        return checks + [_check(f"grant {profile.name}", False, error.message, fix=error.hint)]
    checks += _colab_checks(profile, credentials, probe_keepalive=probe_keepalive)
    return checks


def _colab_checks(profile, credentials, *, probe_keepalive: bool = False) -> list[dict]:
    from .colab import ColabApi, PublicApi
    from .runtimes import _local_sessions

    name = profile.name
    checks = []
    with ColabApi(credentials, quota_project=profile.quota_project) as tunnel:
        try:
            live = tunnel.assignments()
            checks.append(_check(f"tunnel listing {name}", True, f"{len(live)} runtime(s), schema as expected"))
        except GcError as error:
            live = []
            checks.append(_check(f"tunnel listing {name}", False, f"{error.reason}: {error.message}", fix=error.hint))
        from .runtimes import missing_sessions, sessions_readable

        lost = missing_sessions(profile, live, _local_sessions(profile)) if sessions_readable(profile) else []
        if lost:
            checks.append(_check(f"sessions {name}", False, "still listed without a local session: "
                                 + ", ".join(f"{m['name']} ({m['endpoint']})" for m in lost), level="warn",
                                 fix=f"gc_profile -p {name} ps --repair"))
        try:
            info = tunnel.ccu_info()
            checks.append(_check(f"meter {name}", True,
                                 f"balance {info.get('currentBalance')} CU, rate {info.get('consumptionRateHourly')} "
                                 f"CU/h, {info.get('assignmentsCount')} runtime(s)"))
        except GcError as error:
            checks.append(_check(f"meter {name}", False, f"{error.reason}: {error.message}", fix=error.hint,
                                 level="warn"))
        # Pinging the keep-alive route touches a live runtime, so doctor does it only when asked
        # (--probe-keepalive). Measured: the ping does not count as activity (it delays no reclaim).
        sessions = _local_sessions(profile) if probe_keepalive else {}
        probe = next((s for s in sessions.values() if any(a.endpoint == s.endpoint for a in live)), None)
        if probe is not None:
            try:
                verdict = tunnel.keep_alive(probe.endpoint)
            except GcError as error:
                verdict = error.reason
            checks.append(_check(f"keep-alive route {name}", verdict in ("ok", "unknown"), f"{probe.endpoint}: {verdict}",
                                 level="warn", fix="Keep-alive falls back to exec mode on its own."))
    with PublicApi(credentials, quota_project=profile.quota_project) as public:
        try:
            public.assignments()
            # Reachable is not proven: assign, release and their replies have never been observed.
            checks.append(_check(f"public API {name}", False, "reachable, but the public backend is unverified "
                                 "(assign/release never observed live; colab.py lists the guesses)", level="warn",
                                 fix="Keep the tunnel backend while it works; try one up/down before relying on it."))
        except GcError as error:
            hint = ("Set a quota project with the Colaboratory API enabled: gc_profile set "
                    f"{name} --quota-project PROJECT") if not profile.quota_project else error.hint
            checks.append(_check(f"public API {name}", None if not profile.quota_project else False,
                                 f"{error.reason} (only needed when Google turns the tunnel API down)", fix=hint,
                                 level="warn"))
    return checks


def run(args, out: Output):
    from . import keepalive, ledger

    offline = getattr(args, "offline", False)
    checks = _host_checks()
    if not offline:
        checks += _upstream_news()
    try:
        config = Config.load()
        checks.append(_check("profiles file", True,
                             f"{config_path()} ({len(config.profiles)} profiles, default {config.default})"))
    except GcError as error:
        checks.append(_check("profiles file", False, error.message, fix=error.hint))
        config = None
    if config is not None:
        for profile in config.all_profiles():
            checks += _profile_checks(profile, online=not offline,
                                      probe_keepalive=getattr(args, "probe_keepalive", False))
    open_items = ledger.open_items()
    runtimes = [i for i in open_items if i["event"] == "runtime.create"]
    intents = [i for i in open_items if i["event"] == "runtime.assigning"]
    checks.append(_check("ledger", not runtimes and not intents,
                         f"{len(runtimes)} runtime(s) created and not recorded as released, {len(intents)} "
                         "assign(s) interrupted before Colab answered" if runtimes or intents
                         else f"nothing left open ({data_dir() / 'ledger.jsonl'})",
                         level="warn", fix="gc_profile ps --all  (closes what is confirmed gone), then gc_profile down ENDPOINT"))
    if config is not None:
        from .runtimes import _local_sessions

        for profile in config.all_profiles():
            statuses = keepalive.all_status(profile)
            sessions = _local_sessions(profile) if statuses else {}
            for status in statuses:
                if status.get("state") == keepalive.UNKNOWN:
                    checks.append(_check(f"keepalive {profile.name}/{status['name']}", False,
                                         f"its record does not parse ({status['error']['message']}); a supervisor "
                                         "may still run for it", level="warn",
                                         fix=f"gc_profile -p {profile.name} keepalive stop {status['name']} (a stop "
                                             "file any supervisor obeys), then start it again"))
                    continue
                if status.get("state") in keepalive.LIVE and status.get("spawn") == "in_job":
                    checks.append(_check(f"keepalive {profile.name}/{status['name']}", False,
                                         "supervisor runs inside the job object of whatever started it (spawn "
                                         "in_job: no breakaway, WMI failed); it ends when that job does (a closed "
                                         "terminal, an agent's sandbox)", level="warn",
                                         fix=f"from a plain terminal: gc_profile -p {profile.name} keepalive stop "
                                             f"{status['name']}, then keepalive start {status['name']} (see "
                                             "docs/internals.md, the spawn path)"))
                    continue
                if not keepalive.watches(status, sessions):
                    continue  # its runtime has no session any more (or NAME names a later one): nothing to keep
                fix = f"gc_profile -p {profile.name} keepalive resume"
                why = keepalive.ineffective(status)
                if status.get("state") == "dead":
                    problem = "supervisor died"
                elif keepalive.gave_up(status):
                    problem = f"supervisor gave up ({status['stopReason']}) while the runtime still has a session"
                elif why:
                    how = ("runs in ping mode, which" if why == "ping" else
                           f"runs every {float(status['intervalMinutes']):g} min (more than "
                           f"{keepalive.MAX_INTERVAL:g}), too seldom to make up a failed cycle; that")
                    problem = (f"supervisor {how} does not keep Colab from reclaiming the runtime (about 3 h "
                               "without kernel activity)")
                    fix = (f"gc_profile -p {profile.name} keepalive stop {status['name']}, then "
                           f"gc_profile -p {profile.name} keepalive start {status['name']}")
                else:
                    continue
                checks.append(_check(f"keepalive {profile.name}/{status['name']}", False, problem,
                                     level="warn", fix=fix))
    failed = [c for c in checks if c["state"] == "error"]

    def human(d):
        marks = {"ok": "[ ok ]", "warn": "[warn]", "error": "[FAIL]", "info": "[info]"}
        for c in d["checks"]:
            print(f"{marks[c['state']]} {c['check']}: {c['detail']}")
            if c.get("fix"):
                print(f"       fix: {c['fix']}")

    error = None
    if failed:
        error = {"reason": "checks_failed", "message": f"{len(failed)} check(s) failed: "
                 + ", ".join(c["check"] for c in failed) + ".", "hint": "See each check's fix."}
    out.result({"checks": checks, "failed": len(failed)}, human, error=error)
