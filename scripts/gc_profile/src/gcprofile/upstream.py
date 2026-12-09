"""Run the official `colab` CLI inside one profile's isolated home.

The official CLI resolves `~` for its sessions, settings, history and log,
and keeps its token in one global keyring slot. For a profile we point `~`
(USERPROFILE/HOME) at the profile's home and the keyring at the profile's
sealed secrets, so every account has its own sessions and grant, and the
real ~/.config/colab-cli is never touched.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys

from .config import Profile, ensure_profile_layout, profile_dir, profile_home
from .errors import GcError, UsageError, redact
from .fsutil import NO_CWD_EXE_SEARCH
from .keyring_backend import PROFILE_DIR_ENV
from .sessionstore import REMOVERS

# Variables from an outer Google tool that would hand the child other
# credentials or another keyring. The official CLI's own tuning knobs
# (COLAB_CLI_REQUEST_TIMEOUT, _ASSIGN_RETRIES, _RETRY_BACKOFF) pass through.
SCRUB = ("GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_CONFIG", "PYTHON_KEYRING_BACKEND", "KEYRING_PROPERTY_",
         "COLAB_CLI_PUBLIC_API", "GC_PROFILE_DIR")
# The backend the official CLI allocates through inside a profile: 0.8.x through the tunnel API, until the pin
# moves to 1.0 (public API + quota project, google-colab-cli#289). profile_env sets it, the ledger records it,
# and a pass-through may not change it (REFUSED).
PUBLIC_API = False
PASSTHROUGH_BACKEND = "public" if PUBLIC_API else "tunnel"


def scrubbed(key: str) -> bool:
    """`key` is one profile_env drops (and spawn.allowed_env never passes on)."""
    key = key.upper()
    return any(key == s or (s.endswith("_") and key.startswith(s)) for s in SCRUB)


def profile_env(profile: Profile, base: dict | None = None) -> dict[str, str]:
    ensure_profile_layout(profile.name)
    env = dict(os.environ if base is None else base)
    for key in list(env):
        if scrubbed(key):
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
    env["COLAB_CLI_PUBLIC_API"] = "1" if PUBLIC_API else "0"
    # Never import from the current directory: the official CLI's ssh re-runs `python -m colab_cli.cli` as
    # its ProxyCommand, from wherever ssh was started, and -m puts that directory first on sys.path.
    env["PYTHONSAFEPATH"] = "1"
    if os.name == "nt":
        # Its ssh and ssh-keygen, which it runs by a bare name, never from the current directory.
        env[NO_CWD_EXE_SEARCH] = "1"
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
# The official CLI's global options a pass-through may not give (by their parameter names in its command
# line): each points it at another sessions file, OAuth client or backend than the profile's.
REFUSED = {"config": "--config", "client_oauth_config": "-c/--client-oauth-config",
           "public_api": "--public-api/--no-public-api"}

# The official CLI's commands that may assign a runtime (and so write a session): `new` (and its alias
# `start`), `run`, and `ssh`, which creates the session it does not find (`ssh --proxy-mode` too). `exec`
# refuses without a session in 0.8.1; it is held to the same rule. They are not run while the profile's
# sessions cannot be read: the official CLI would read them as none and create a runtime for one it does
# not find.
MAY_ASSIGN = frozenset({"new", "run", "ssh", "exec"})


def command_word(words: list[str]) -> str | None:
    """The official CLI's command in a pass-through's words (see read_words)."""
    return read_words(words)[0]


def read_words(words: list[str]) -> tuple[str | None, dict]:
    """A pass-through's words as the official CLI's own parser reads them: (its command, by its command's
    first name, so `start` is `new`; None when there is none; {its options given: their values}, with
    `help` for a -h/--help, global or the command's). A REFUSED option is a usage error, help or not."""
    from .compat import parse_command_line

    try:
        command, given, options = parse_command_line(words)
    except Exception as error:  # noqa: BLE001 (what the official CLI itself would refuse)
        raise UsageError(f"The official CLI's arguments do not parse: {_said(error)}") from None
    refused = sorted(REFUSED[name] for name in given if name in REFUSED)
    if refused:
        raise UsageError(f"{', '.join(refused)} cannot be given to the official CLI inside gc_profile: the profile "
                         "decides its sessions file, OAuth client and backend.",
                         hint="Leave the option out (GC_PROFILE_OAUTH_CLIENT names an OAuth client of your own).")
    return command, {**options, **({"help": True} if "help" in given else {})}


def _stop_options(words: list[str]) -> dict:
    """`colab stop WORDS`'s options as the official CLI's own parser reads them (read_words): `session` (-s,
    --session, -sNAME, --session=NAME) and `allSessions` (--all); {} when they do not parse."""
    try:
        return read_words(words)[1]
    except Exception:  # noqa: BLE001 (the official CLI refused them too, and stopped nothing)
        return {}


def _stop_targets(options: dict, sessions: dict) -> dict:
    """The sessions a `colab stop` with these options (_stop_options) names: -s/--session NAME-or-endpoint;
    --all, or none named, every one."""
    named = options.get("session")
    if named is None:
        return dict(sessions)
    return {name: entry for name, entry in sessions.items() if named in (name, entry.get("endpoint"))}


def _history_path(profile: Profile, name: str | None):
    """The official CLI's history log for a session (or for the endpoint a stop by endpoint logs under)."""
    from .compat import HISTORY_DIR

    if not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", name or "") or name.startswith("."):
        return None
    return profile_home(profile.name).joinpath(*HISTORY_DIR, f"{name}.jsonl")


def _history_size(path) -> int:
    try:
        return path.stat().st_size if path is not None else 0
    except OSError:
        return 0


# How long a session the official CLI just stopped may stay listed before it is left to ps (seconds).
STOP_VERIFY_SECONDS = 10.0


def _suppressed():
    return contextlib.suppress(Exception)


# How long the listing after a cut-short write may take (seconds): the official CLI's exit code waits on it.
RECOVER_SECONDS = 30.0


def _listing_within(profile: Profile, seconds: float):
    """Colab's listing for `profile`, or None when it cannot be had within `seconds` (best effort)."""
    import threading

    box: dict = {}

    def ask():
        try:
            from .colab import api_for

            with api_for(profile, retries=0) as api:
                box["live"] = api.assignments()
        except BaseException as error:  # noqa: BLE001 (best effort: said as a warning)
            box["error"] = error

    worker = threading.Thread(target=ask, daemon=True)
    worker.start()
    worker.join(seconds)
    return box.get("live")


class SessionsGuard:
    """gc_profile's sessions around one run of the official CLI (see gcprofile/sessionstore.py).

    Before, under the store's lock: refuse unreadable sessions when `require`, write the plain file the
    official CLI reads, and keep what it was handed (in this process only). After, under the lock: absorb
    what it added, and mirror. Then: a session it was handed and dropped from its file is checked with
    Colab, and dropped only once two signals agree its runtime is gone; when its last write was cut short,
    after a command that may assign, a listed runtime nothing accounts for is recorded unnamed; and the
    sessions it created are recorded in the ledger.
    """

    def __init__(self, profile: Profile, words: list[str], *, require: bool | None = None,
                 command: str | None = None):
        from .runtimes import _store

        self.profile = profile
        self.words = list(words)
        self.command = command or command_word(self.words)
        self.require = self.command in MAY_ASSIGN if require is None else require
        self.store = _store(profile)
        self.handed: dict | None = None  # the sessions written for the official CLI (None: none could be read)
        self.answer: dict | None = None
        self.created: list[str] = []  # endpoints of the sessions the official CLI created (recorded in the ledger)
        self.marks: dict[str, int] = {}  # a stop's history logs (by session name and endpoint): their size before
        self.exit_code: int | None = None  # the official CLI's, once it ran (its caller sets it)

    def __enter__(self):
        self.handed = self.store.begin_passthrough(require=self.require)
        if self.command in REMOVERS:
            with _suppressed():
                self.marks = {key: _history_size(_history_path(self.profile, key)) for name, entry in
                              (self.handed or {}).items() for key in (name, entry.get("endpoint")) if key}
        return self

    def __exit__(self, *exc):
        from .runtimes import ledger_new_sessions

        # Nothing here may stand in for the official CLI's own exit code (or its exception): each failure is
        # a warning, and the next gc_profile read absorbs again.
        try:
            self.answer = answer = self.store.end_passthrough(self.handed)
        except Exception as error:  # noqa: BLE001
            print(f"warn: could not read {self.store.path} after the official CLI: {_said(error)}", file=sys.stderr)
            return False
        if self.handed is None or answer["sessions"] is None:
            return False
        for theirs, ours in answer["renamed"].items():
            print(f"info: the official CLI named a new runtime '{theirs}', which already names another runtime in "
                  f"'{self.profile.name}'; its session is '{ours}' ({answer['sessions'][ours].get('endpoint')}).",
                  file=sys.stderr)
        for step in (self._cut_short, self._dropped):
            try:
                step(answer)
            except Exception as error:  # noqa: BLE001
                print(f"warn: could not settle what the official CLI changed: {_said(error)}", file=sys.stderr)
        try:
            self.created += ledger_new_sessions(self.profile, {e.get("endpoint") for e in self.handed.values()},
                                                self.command or "?")
        except Exception as error:  # noqa: BLE001
            print(f"warn: could not record the sessions the official CLI created: {_said(error)}", file=sys.stderr)
        return False

    def _stopped(self, name: str, entry: dict, dropped: dict) -> bool:
        """Whether `colab stop` stopped this session itself (and unassigned it), rather than pruning it because
        one listing missed it (`--all`, or no -s, lists before it stops). Its history log says which: the last
        session_terminated appended in this run (under the session's name, or the endpoint a stop by endpoint
        logs under), user_requested or pruned (compat.HISTORY_*). With nothing to read there, and only when the
        official CLI exited 0: the session -s names, or with neither -s nor --all the only session it was
        handed (the one it resolves to); never one of --all's. Its options are read by its own parser."""
        from .compat import HISTORY_STOPPED, HISTORY_TERMINATED

        reason = None
        for key in (name, entry.get("endpoint")):
            path = _history_path(self.profile, key)
            if path is None:
                continue
            with _suppressed():
                with open(path, "rb") as log:
                    log.seek(self.marks.get(key, 0))
                    tail = log.read().decode("utf-8", "replace")
                for line in tail.splitlines():
                    with _suppressed():
                        event = json.loads(line)
                        if isinstance(event, dict) and event.get("event_type") == HISTORY_TERMINATED:
                            reason = event.get("reason")
        if reason is not None:
            return reason == HISTORY_STOPPED
        if self.exit_code != 0:
            return False  # it failed (or was cut short): nothing says it unassigned anything
        options = _stop_options(self.words)
        if options.get("session") is not None:
            return name in _stop_targets(options, dropped)
        return not options.get("allSessions") and list(self.handed or {}) == [name]

    def _dropped(self, answer: dict) -> None:
        """Sessions the official CLI was handed and dropped (`colab stop`, or its prune of what one listing
        missed); after a `stop` whose write was cut short, the ones it named. One `colab stop` stopped itself
        (_stopped) is a release once Colab no longer lists it, as `down`'s own is: its proxy keeps answering
        for minutes after an unassign, so it is not asked. Any other is dropped only once Colab confirms its
        runtime gone (two signals, judge_gone), and kept otherwise. One stopped that Colab still lists after
        STOP_VERIFY_SECONDS is kept with a runtime.stop_requested record: the check that later confirms it gone
        (ps, exec, the keep-alive, down) records its release (runtime.release; its join runtime_released)."""
        dropped = answer["vanished"]
        if answer["plain"] != "ok" and self.command in REMOVERS:
            handed = {e.get("endpoint") for e in self.handed.values()}
            dropped = _stop_targets(_stop_options(self.words), {n: e for n, e in answer["sessions"].items()
                                                                if e.get("endpoint") in handed})
        if not dropped:
            return
        from .colab import api_for
        from .runtimes import forget_gone, judge_gone, verify_gone

        stopped = {name for name, entry in dropped.items()
                   if self.command in REMOVERS and self._stopped(name, entry, dropped)}
        gone, released = [], set()
        with _suppressed():
            with api_for(self.profile) as api:
                for name, entry in dropped.items():
                    liveness = {"endpoint": entry["endpoint"], "url": entry.get("url"), "token": entry.get("token"),
                                "expires": entry.get("token_expires_at")}
                    if name in stopped and verify_gone(api, endpoint=entry["endpoint"], released=True,
                                                       url=entry.get("url"), wait=STOP_VERIFY_SECONDS) is True:
                        gone.append(name)
                        released.add(name)
                    # A session pruned after one listing missed it waits for a second miss when only the meter
                    # agrees; one stopped that Colab still lists is judged the same way.
                    elif judge_gone(api, self.profile, liveness) is True:
                        gone.append(name)
                        if name in stopped:
                            released.add(name)
        from . import ledger

        for name in sorted(stopped - set(gone)):
            with _suppressed():
                ledger.record("runtime.stop_requested", profile=self.profile.name, name=name,
                              endpoint=dropped[name]["endpoint"],
                              note=f"stopped by the official CLI (colab {self.command}), still listed")
        for name in gone:
            with _suppressed():
                # A pass-through has no JSON answer of its own: a join whose key gc_profile did not mint stays
                # open, for the next ps to close and report (tailnetWarnings), once. One `colab stop` stopped is
                # a release (runtime.release, verifiedGone; a minted join closes as runtime_released).
                forget_gone(self.profile, name, dropped[name]["endpoint"], defer_unminted=True,
                            released=name in released,
                            note=(f"stopped by the official CLI (colab {self.command}), no longer listed"
                                  if name in released else
                                  f"dropped by the official CLI (colab {self.command}), confirmed gone"))
        for name in sorted(set(dropped) - set(gone)):
            print(f"info: kept '{name}' ({dropped[name]['endpoint']}): the official CLI "
                  + ("stopped it, but Colab still lists it (its release is recorded once ps confirms it gone)"
                     if name in stopped else "dropped its session, but Colab does not confirm its runtime gone")
                  + f" (check: gc_profile -p {self.profile.name} ps).", file=sys.stderr)

    def _cut_short(self, answer: dict) -> None:
        """The official CLI's last write to sessions.json was cut short (killed between its truncate and its
        write): what it wrote is unknown, so gc_profile's copy stands (and was written back). After a command
        that may assign, the runtime it got, if any, has no session: each listed runtime that no session
        names, that was not handed to the official CLI, that gc_profile did not release and that the ledger
        has no open record of is recorded as created (`purpose: passthrough`, unnamed, `unconfirmed`: a
        runtime started elsewhere meanwhile, a browser's, looks the same, so `down --all` leaves it to
        `adopt`)."""
        if answer["plain"] == "ok":
            return
        from . import ledger

        print(f"warn: the official CLI's last write to {self.store.path} was cut short; kept gc_profile's copy "
              "and wrote it back.", file=sys.stderr)
        if self.command not in MAY_ASSIGN:
            return
        live = _listing_within(self.profile, RECOVER_SECONDS)
        if live is None:
            print(f"warn: could not list '{self.profile.name}''s runtimes to find one the official CLI (colab "
                  f"{self.command}) may have started; check: gc_profile -p {self.profile.name} ps", file=sys.stderr)
            return
        accounted = ({e.get("endpoint") for e in (*self.handed.values(), *answer["sessions"].values())}
                     | ledger.released_endpoints() | {item.get("endpoint") for item in ledger.open_items()})
        found = []
        for item in live:
            if not item.endpoint or item.endpoint in accounted:
                continue
            ledger.record("runtime.create", profile=self.profile.name, email=self.profile.email,
                          endpoint=item.endpoint, key=item.endpoint, backend=PASSTHROUGH_BACKEND,
                          purpose="passthrough", shape=item.shape, accelerator=item.accelerator, unconfirmed=True,
                          note=f"listed after the official CLI (colab {self.command}) was cut short mid-write; "
                               "no session names it")
            found.append(item.endpoint)
        if found:
            self.created += found
            print(f"warn: {', '.join(found)} has no session (the official CLI's write was cut short) and is "
                  f"recorded in the ledger; if it is the one colab {self.command} started, name it: gc_profile -p "
                  f"{self.profile.name} adopt ENDPOINT --name NAME, or release it: gc_profile -p "
                  f"{self.profile.name} down ENDPOINT", file=sys.stderr)


def _said(error: BaseException) -> str:
    return error.message if isinstance(error, GcError) else f"{type(error).__name__}: {redact(str(error))}"


def exec_passthrough(profile: Profile, args: list[str], *, require: bool | None = None, guarded: bool = True,
                     command: str | None = None) -> int:
    """Hand the terminal to the official CLI and return its exit code.

    Every run goes through SessionsGuard (`guarded=False` only for help and version words, which touch no
    session). `require`: refuse while the sessions cannot be read (default: when the command may assign).
    `command`: the command of words gc_profile built itself (ssh, proxy), which then need no parsing.
    """
    if not guarded:
        return _call(profile, args)
    command = command or command_word(args)
    if command in BLOCKED:
        raise GcError("blocked_command", f"`colab {command}` is disabled inside gc_profile.", hint=BLOCKED[command],
                      exit_code=2)
    with SessionsGuard(profile, args, require=require, command=command) as guard:
        guard.exit_code = _call(profile, args)
        return guard.exit_code


def _call(profile: Profile, args: list[str]) -> int:
    """The official CLI with this terminal (as subprocess.call)."""
    process = subprocess.Popen(colab_command(*args), env=profile_env(profile), **child_io())
    try:
        return process.wait()
    except KeyboardInterrupt:
        process.kill()
        process.wait()
        return 130
    except BaseException:
        process.kill()
        process.wait()
        raise


def run_teeing_stderr(profile: Profile, args: list[str], env: dict[str, str] | None = None, *,
                      guard: SessionsGuard | None = None) -> tuple[int, str]:
    """Run the official CLI non-interactively: stdout passes through, stderr is shown and kept.

    For `colab new`, whose stderr says why an allocation failed (e.g.
    "Backend returned HTTP 503"): gc_profile reads it to honour the throttle. Inside `guard` (the caller's,
    to read what it created), else a SessionsGuard of its own.
    """
    with contextlib.ExitStack() as stack:
        guard = guard or stack.enter_context(SessionsGuard(profile, args))
        code, stderr = _tee(profile, args, env)
        guard.exit_code = code
        return code, stderr


def _tee(profile: Profile, args: list[str], env: dict[str, str] | None) -> tuple[int, str]:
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
