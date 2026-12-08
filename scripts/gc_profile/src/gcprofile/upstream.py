"""Run the official `colab` CLI inside one profile's isolated home.

The official CLI resolves `~` for its sessions, settings, history and log,
and keeps its token in one global keyring slot. For a profile we point `~`
(USERPROFILE/HOME) at the profile's home and the keyring at the profile's
sealed secrets, so every account has its own sessions and grant, and the
real ~/.config/colab-cli is never touched.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys

from .config import Profile, ensure_profile_layout, profile_dir, profile_home
from .errors import GcError, redact
from .keyring_backend import PROFILE_DIR_ENV
from .sessionstore import REMOVERS

# Variables from an outer Google tool that would hand the child other
# credentials or another keyring. The official CLI's own tuning knobs
# (COLAB_CLI_REQUEST_TIMEOUT, _ASSIGN_RETRIES, _RETRY_BACKOFF) pass through.
SCRUB = ("GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_CONFIG", "PYTHON_KEYRING_BACKEND", "KEYRING_PROPERTY_",
         "COLAB_CLI_PUBLIC_API", "GC_PROFILE_DIR")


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

# The official CLI's commands that may assign a runtime (and so write a session): `new`, `run`, and `ssh`, which
# creates the session it does not find (`ssh --proxy-mode` too). `exec` refuses without a session in 0.8.1; it is
# held to the same rule. They are not run while the profile's sessions cannot be read: the official CLI would
# read them as none and create a runtime (and a session written over the file) for one it does not find.
MAY_ASSIGN = frozenset({"new", "run", "ssh", "exec"})
# The official CLI's global options that take a value (before the command word).
VALUE_OPTIONS = frozenset({"--auth", "--config"})


def command_word(words: list[str]) -> str | None:
    """The official CLI's command in a pass-through's words: the first that is no global option or its value."""
    it = iter(words)
    for word in it:
        if word == "--":
            return None
        if word.startswith("-"):
            if word in VALUE_OPTIONS:
                next(it, None)
            continue
        return word
    return None


def _stop_targets(words: list[str], sessions: dict) -> dict:
    """The sessions `colab stop WORDS` names: -s/--session NAME-or-endpoint; --all, or none named, every one."""
    named = None
    it = iter(words)
    for word in it:
        if word in ("-s", "--session"):
            named = next(it, None)
        elif word.startswith("--session="):
            named = word.split("=", 1)[1]
    if named is None:
        return dict(sessions)
    return {name: state for name, state in sessions.items() if named in (name, state.endpoint)}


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

    Before, under the store's lock: reconcile, refuse unreadable sessions when `require`, write the plain file
    the official CLI reads, journal the run. After, under the lock: merge what it changed onto gc_profile's
    current copy (a parallel up or down may have written meanwhile), mirror, drop the journal; then record the
    sessions it created in the ledger and, when its last write was cut short, say so (after `colab stop`, a
    session it named is dropped once Colab confirms the runtime gone).
    """

    def __init__(self, profile: Profile, words: list[str], *, require: bool | None = None):
        from .runtimes import _store

        self.profile = profile
        self.words = list(words)
        self.command = command_word(self.words)
        self.require = self.command in MAY_ASSIGN if require is None else require
        self.store = _store(profile)
        self.journal = None
        self.answer: dict | None = None
        self.created: list[str] = []  # endpoints of the sessions the official CLI created (recorded in the ledger)

    def __enter__(self):
        self.journal = self.store.begin_passthrough(self.words, require=self.require)
        if self.journal and self.journal.get("plainWas") == "damaged":
            print(f"warn: {self.store.path} was damaged; wrote gc_profile's copy (generation "
                  f"{self.journal['generation']}) back before running the official CLI", file=sys.stderr)
        return self

    def child(self, pid: int) -> None:
        self.store.note_child(self.journal, pid)

    def __exit__(self, *exc):
        from .runtimes import ledger_new_sessions

        # Nothing here may stand in for the official CLI's own exit code (or its exception): each failure is
        # a warning, and the next gc_profile write reconciles again.
        try:
            self.answer = answer = self.store.end_passthrough(self.journal)
        except Exception as error:  # noqa: BLE001
            print(f"warn: could not reconcile {self.store.path} after the official CLI: {_said(error)}",
                  file=sys.stderr)
            return False
        try:
            if answer["plain"] != "ok" and answer.get("sessions") is not None:
                self._cut_short(answer)
        except Exception as error:  # noqa: BLE001
            print(f"warn: could not settle the official CLI's cut-short write: {_said(error)}", file=sys.stderr)
        if self.journal is not None:
            try:
                self.created += ledger_new_sessions(self.profile, set(self.journal.get("endpoints") or []),
                                                    self.command or (self.words[0] if self.words else "?"))
            except Exception as error:  # noqa: BLE001
                print(f"warn: could not record the sessions the official CLI created: {_said(error)}",
                      file=sys.stderr)
        return False

    def _cut_short(self, answer: dict) -> None:
        """The official CLI's last write to sessions.json was cut short (killed between its truncate and its
        write): what it wrote is unknown, so gc_profile's copy stands (and was written back). Except after
        `colab stop`, which writes only once Colab released the runtime: a session it named is dropped when
        Colab confirms the runtime gone (two signals), and kept otherwise."""
        print(f"warn: the official CLI's last write to {self.store.path} was cut short; kept gc_profile's copy "
              f"(generation {answer['generation']}) and wrote it back. `gc_profile ps` shows a runtime it may have "
              "started without a name.", file=sys.stderr)
        if self.command in MAY_ASSIGN and self.journal is not None:
            self._record_unnamed()
        if self.command not in REMOVERS:
            return
        from .colab import api_for
        from .runtimes import forget_gone

        targets = _stop_targets(self.words, self.store.list())
        gone = []
        with _suppressed():
            with api_for(self.profile) as api:
                for name, state in targets.items():
                    if api.confirm_gone(endpoint=state.endpoint, url=state.url, token=state.token,
                                        expires=state.token_expires_at):
                        gone.append(name)
        for name in gone:
            with _suppressed():
                forget_gone(self.profile, name, targets[name].endpoint,
                            note="stopped by the official CLI (colab stop), whose write was cut short")
        kept = sorted(set(targets) - set(gone))
        if kept:
            print(f"warn: kept {', '.join(kept)}: Colab does not confirm its runtime gone (check: gc_profile -p "
                  f"{self.profile.name} ps).", file=sys.stderr)


    def _record_unnamed(self) -> None:
        """After a command that may assign, whose write was cut short (killed between its truncate and its
        write): the runtime it got, if any, has no session. Each listed runtime that no session names, that
        was not handed to the official CLI, that gc_profile did not release and that the ledger has no open
        record of is recorded as created (`purpose: passthrough`, unnamed, `unconfirmed`: a runtime started
        elsewhere meanwhile, a browser's, looks the same, so `down --all` leaves it to `adopt`)."""
        from . import ledger

        live = _listing_within(self.profile, RECOVER_SECONDS)
        if live is None:
            print(f"warn: could not list '{self.profile.name}''s runtimes to find one the official CLI (colab "
                  f"{self.command}) may have started; check: gc_profile -p {self.profile.name} ps", file=sys.stderr)
            return
        handed = set(self.journal.get("endpoints") or [])
        named = {state.endpoint for state in self.store.list().values()}
        released = self.store.tombstones()
        known = {item.get("endpoint") for item in ledger.open_items()}
        found = []
        for item in live:
            endpoint = item.endpoint
            if not endpoint or endpoint in handed or endpoint in named or endpoint in released or endpoint in known:
                continue
            ledger.record("runtime.create", profile=self.profile.name, email=self.profile.email, endpoint=endpoint,
                          key=endpoint, backend="tunnel", purpose="passthrough", shape=item.shape,
                          accelerator=item.accelerator, unconfirmed=True,
                          note=f"listed after the official CLI (colab {self.command}) was cut short mid-write; "
                               "no session names it")
            found.append(endpoint)
        if found:
            self.created += found
            print(f"warn: {', '.join(found)} has no session (the official CLI's write was cut short) and is "
                  f"recorded in the ledger; if it is the one colab {self.command} started, name it: gc_profile -p "
                  f"{self.profile.name} adopt ENDPOINT --name NAME, or release it: gc_profile -p "
                  f"{self.profile.name} down ENDPOINT", file=sys.stderr)


def _said(error: BaseException) -> str:
    return error.message if isinstance(error, GcError) else f"{type(error).__name__}: {redact(str(error))}"


def exec_passthrough(profile: Profile, args: list[str], *, require: bool | None = None,
                     guarded: bool = True) -> int:
    """Hand the terminal to the official CLI and return its exit code.

    Every run goes through SessionsGuard (`guarded=False` only for help and version words, which touch no
    session). `require`: refuse while the sessions cannot be read (default: when the command may assign).
    """
    for word in args[:1]:
        if word in BLOCKED:
            raise GcError("blocked_command", f"`colab {word}` is disabled inside gc_profile.", hint=BLOCKED[word],
                          exit_code=2)
    if not guarded:
        return _call(profile, args)
    with SessionsGuard(profile, args, require=require) as guard:
        return _call(profile, args, on_start=guard.child)


def _call(profile: Profile, args: list[str], on_start=None) -> int:
    """The official CLI with this terminal (as subprocess.call), its pid handed to `on_start`."""
    process = subprocess.Popen(colab_command(*args), env=profile_env(profile), **child_io())
    try:
        if on_start is not None:
            with _suppressed():
                on_start(process.pid)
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
    if guard is not None:
        return _tee(profile, args, env, guard.child)
    with SessionsGuard(profile, args) as own:
        return _tee(profile, args, env, own.child)


def _tee(profile: Profile, args: list[str], env: dict[str, str] | None, on_start) -> tuple[int, str]:
    process = subprocess.Popen(colab_command(*args), env={**profile_env(profile), **(env or {})},
                               **{**child_io(), "stderr": subprocess.PIPE})
    with _suppressed():
        on_start(process.pid)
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
