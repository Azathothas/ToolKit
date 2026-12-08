"""gc_profile's own copy of a profile's sessions, and the official CLI's plain file beside it.

Two files hold a profile's sessions, in the official CLI's config directory:

  sessions.json     the official CLI's ("plain"). It rewrites it in place (truncate, then write) and reads
                    any damage as "no sessions". gc_profile mirrors its own copy into it, for the official
                    CLI to read.
  sessions.gc.json  gc_profile's: {"format": 1, "sessions": {...}}. Every write replaces it atomically (a
                    temporary file, then a rename; retried for up to WRITE_RETRY_SECONDS while Windows
                    refuses one, then `sessions_write_failed`). Nothing else writes it.

gc_profile's copy is what a profile's sessions are. The plain file can only add to it, by one two-way rule
(absorb()), applied wherever the files are read:
  * an entry whose endpoint gc_profile's copy lacks is taken (the official CLI created it: `new`, `run`,
    the session `ssh` creates), unless the ledger has that endpoint released or gone
    (ledger.released_endpoints): a stale write-back of a runtime gc_profile let go never comes back. A
    name the copy already uses for another runtime is never replaced: the entry gets a name of its own.
  * for an endpoint both have (matched by endpoint, never by name): the fresher token, url and expiry, a
    kernel id the copy lacks, and the official CLI's display fields (last_execution, running).
  * nothing is removed because the plain file lacks it. A runtime the official CLI dropped during a
    pass-through (`colab stop`, or its prune of what one listing missed) is checked with Colab afterwards
    and dropped only once two signals agree it is gone (upstream.SessionsGuard).
  A plain file that is torn, blank, invalid or missing adds nothing.

Every write, under the official CLI's own lock (sessions.json.lock), applies its change to the absorbed
sessions, replaces sessions.gc.json, then mirrors the plain file (a rename too; if Windows refuses it, an
in-place write; if that fails too, a warning: the next write mirrors again). A kill between the two leaves
a plain file that lags, which adds nothing: what it holds that the copy dropped was released first, and is
in the ledger. Each write also removes what older versions and killed writers left: sessions.json.bak,
the sessions.passthroughs/ journals, and temporary files older than TEMP_MAX_AGE (they hold tokens).

Without sessions.gc.json (a profile no current gc_profile wrote yet), the plain file is read as it is, and
the first write makes it gc_profile's copy (a one-time import; a sessions.json.bak is never read). A
sessions.gc.json that does not parse is `sessions_unreadable`, and nothing is written over it until
`gc_profile ps --repair` sets it aside and rebuilds the sessions (repair(), then the listing and the ledger).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .errors import GcError

FORMAT = 1
GC_NAME = "sessions.gc.json"
DAMAGED_NAME = "sessions.gc.json.damaged"  # where ps --repair sets a copy that does not parse aside
# What older versions left beside the sessions: removed by every write.
LEFTOVERS = ("sessions.json.bak", "sessions.passthroughs")
LOCK_TIMEOUT = 60.0
# The official CLI's commands that remove sessions they name: after one whose write was cut short, the
# sessions it named are checked with Colab.
REMOVERS = frozenset({"stop"})
# How long a write of gc_profile's copy is retried while Windows refuses the rename (a scanner holds it).
WRITE_RETRY_SECONDS = 10.0
# A temporary file of an atomic write (it holds tokens) older than this is a leftover: swept.
TEMP_MAX_AGE = 300.0
TOKEN_FIELDS = ("token", "url", "token_expires_at")  # taken from the plain file when its expiry is later
KERNEL_FIELDS = ("kernel_id", "session_id")          # taken when gc_profile's copy has none
DISPLAY_FIELDS = ("last_execution", "running")       # only the official CLI writes (and shows) them


def _expiry(entry: dict | None) -> datetime:
    value = (entry or {}).get("token_expires_at")
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        moment = None
    if moment is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def free_name(endpoint: str, taken, name: str | None = None) -> str:
    """NAME when no name in `taken` is it in any case (keep-alive files would clash on Windows and macOS),
    else a-<the endpoint's last six letters or digits>, with -2, -3... until free."""
    folded = {t.casefold() for t in taken}
    if name and name.casefold() not in folded:
        return name
    base = "a-" + re.sub(r"[^a-z0-9]", "", endpoint.lower())[-6:]
    candidate, suffix = base, 2
    while candidate.casefold() in folded:
        candidate, suffix = f"{base}-{suffix}", suffix + 1
    return candidate


def absorb(ours: dict, theirs: dict | None, released) -> dict:
    """`ours` (gc_profile's sessions) with what `theirs` (the plain file's) adds, by the module docstring's
    rule. `released()`: the endpoints never taken back (asked only when theirs has an endpoint ours lacks)."""
    if not theirs:
        return ours
    result = dict(ours)
    names = {entry.get("endpoint"): name for name, entry in ours.items()}
    refused = None
    for name, entry in theirs.items():
        endpoint = entry.get("endpoint")
        mine = names.get(endpoint)
        if mine is None:
            refused = released() if refused is None else refused
            if endpoint and endpoint not in refused:
                mine = names[endpoint] = free_name(endpoint, result, name)
                result[mine] = {**entry, "name": mine}
            continue
        current = result[mine]
        updated = {**current, **{key: entry.get(key) for key in DISPLAY_FIELDS}}
        if _expiry(entry) > _expiry(current):
            updated.update({key: entry.get(key) for key in TOKEN_FIELDS})
        for key in KERNEL_FIELDS:
            if current.get(key) is None:
                updated[key] = entry.get(key)
        result[mine] = updated
    return result


def _released() -> set:
    from .ledger import released_endpoints

    return released_endpoints()


class View:
    """What the files say, read under the lock."""

    def __init__(self):
        self.sessions: dict | None = None  # name -> SessionState as JSON, absorbed; None: unreadable
        self.source = "none"               # gc, plain (not imported yet), empty, none (unreadable)
        self.gc: dict | None = None        # gc_profile's copy as stored, when it parses
        self.gc_state = "missing"          # ok, missing, damaged
        self.plain: dict | None = None     # the plain file's sessions, when it parses
        self.plain_state = "missing"       # ok, missing, damaged (torn, blank, invalid)


def store_class():
    """The store class (made once: it subclasses the official CLI's StateStore)."""
    if _CLASS:
        return _CLASS[0]
    from colab_cli.state import SessionState, StateStore

    from .fsutil import atomic_write

    def normal(data) -> dict:
        """A sessions mapping as the official CLI would write it back; raises on what it would read as {}."""
        if not isinstance(data, dict):
            raise ValueError("not an object")
        return {key: SessionState(**value).model_dump(mode="json") for key, value in data.items()}

    def states(data: dict) -> dict:
        return {key: SessionState(**value) for key, value in data.items()}

    class SafeStateStore(StateStore):
        """colab_cli's StateStore, on gc_profile's own copy (see the module docstring)."""

        def __init__(self, path: str):
            super().__init__(path)
            self.gc_path = Path(self.path).parent / GC_NAME

        # ---- reading -----------------------------------------------------------------------------

        @staticmethod
        def _read_text(path) -> str | None:
            try:
                with open(path, encoding="utf-8") as handle:
                    return handle.read()
            except FileNotFoundError:
                return None

        def _view(self) -> View:
            view = View()
            text = self._read_text(self.path)
            if text is not None:
                try:
                    view.plain, view.plain_state = normal(json.loads(text)), "ok"
                except Exception:  # noqa: BLE001 (torn, blank, invalid, or entries the official CLI refuses)
                    view.plain_state = "damaged"
            stored = self._read_text(self.gc_path)
            if stored is not None:
                try:
                    data = json.loads(stored)
                    if not isinstance(data, dict) or data.get("format") != FORMAT:
                        raise ValueError("not this format")
                    view.gc, view.gc_state = normal(data["sessions"]), "ok"
                except Exception:  # noqa: BLE001 (older keys - generation, tombstones, base - are ignored)
                    view.gc_state = "damaged"
            if view.gc is not None:
                view.sessions, view.source = absorb(view.gc, view.plain, _released), "gc"
            elif view.gc_state == "missing" and view.plain is not None:
                view.sessions, view.source = view.plain, "plain"  # the one-time import, as it is
            elif view.gc_state == "missing" and (text is None or not text.strip()):
                view.sessions, view.source = {}, "empty"  # nothing yet (the official CLI opens a new file a+)
            return view

        def view(self) -> View:
            with _timed(self), self._rwlock.read_lock(timeout=LOCK_TIMEOUT):
                return self._view()

        # ---- writing -----------------------------------------------------------------------------

        def _write_gc(self, sessions: dict) -> None:
            """Replace gc_profile's copy; while Windows refuses the rename (a scanner or a sync client holds
            the file), retried for up to WRITE_RETRY_SECONDS. Failing: sessions_write_failed."""
            # "generation": gc_profile before round 14 refuses a copy without one (it is not read here).
            content = (json.dumps({"format": FORMAT, "generation": 1, "sessions": sessions}, indent=2)
                       + "\n").encode("utf-8")
            deadline = time.monotonic() + WRITE_RETRY_SECONDS
            pause = 0.1
            while True:
                try:
                    atomic_write(self.gc_path, content, private=True)
                    return
                except PermissionError as error:
                    if time.monotonic() + pause > deadline:
                        failure = error
                        break
                    time.sleep(pause)
                    pause = min(pause * 2, 1.0)
                except OSError as error:  # a full disk, a read-only folder: retrying changes nothing
                    failure = error
                    break
            raise GcError("sessions_write_failed",
                          f"Could not write {self.gc_path} ({type(failure).__name__}: {failure}); the sessions "
                          "are as they were before this change.",
                          hint="Something holds the file open (a virus scanner, a sync client) or the disk is "
                               "full; retry. A runtime just assigned is in the ledger: gc_profile ps --repair "
                               "restores its session.") from None

        def _write_plain(self, sessions: dict) -> None:
            """Mirror `sessions` into the plain file (a failure is a warning: the next write mirrors again)."""
            content = json.dumps(sessions, indent=2)  # as the official CLI writes it
            try:
                try:
                    atomic_write(Path(self.path), content.encode("utf-8"), private=True)
                except PermissionError:
                    # Windows refused the rename (something outside gc_profile and the official CLI holds the
                    # file open): write it in place. A torn result adds nothing; gc_profile's copy is saved.
                    with open(self.path, "w", encoding="utf-8") as handle:
                        handle.write(content)
                        handle.flush()
                        os.fsync(handle.fileno())
            except OSError as error:
                print(f"warn: could not write {self.path} ({type(error).__name__}); gc_profile's copy has the "
                      "sessions, and the next write mirrors them again", file=sys.stderr)

        def _commit(self, view: View, sessions: dict) -> None:
            """Make `sessions` what both files say: gc_profile's copy first, then the mirror."""
            if view.gc != sessions:
                self._write_gc(sessions)
            if view.plain != sessions:
                self._write_plain(sessions)
            self._sweep()

        def _sweep(self) -> None:
            """Older versions' leftovers (they hold tokens or session names), and temporary files of atomic
            writes (`.sessions*.tmp`, with tokens) that a killed writer left, older than TEMP_MAX_AGE."""
            folder = Path(self.path).parent
            now = time.time()
            for name in LEFTOVERS:
                path = folder / name
                with contextlib.suppress(OSError):
                    if path.is_dir():
                        for item in path.iterdir():
                            item.unlink()
                        path.rmdir()
                    else:
                        path.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                for path in folder.glob(".sessions*.tmp"):
                    with contextlib.suppress(OSError):
                        if now - path.stat().st_mtime > TEMP_MAX_AGE:
                            path.unlink()

        def _refuse(self) -> None:
            raise GcError("sessions_unreadable", f"gc_profile's copy of the sessions ({self.gc_path}) does not "
                          "parse; refusing to write over the sessions it may still hold.",
                          hint="gc_profile ps --repair sets it aside and rebuilds the sessions from sessions.json, "
                               "Colab's listing and the ledger; then retry.")

        @contextlib.contextmanager
        def _writing(self):
            with _timed(self), self._rwlock.write_lock(timeout=LOCK_TIMEOUT):
                yield self._view()

        def transact(self, change=None) -> dict:
            """Apply `change` (sessions -> sessions; None: just absorb and mirror) under the lock."""
            with self._writing() as view:
                if view.sessions is None:
                    self._refuse()
                sessions = change(dict(view.sessions)) if change else dict(view.sessions)
                self._commit(view, sessions)
                return sessions

        # ---- the official CLI's API, on this store --------------------------------------------------

        def sessions_or_none(self) -> dict | None:
            """The sessions ({} when there are none yet); None when they cannot be read (unknown, not "none")."""
            view = self.view()
            return None if view.sessions is None else states(view.sessions)

        def list(self):
            return self.sessions_or_none() or {}

        def get(self, name: str):
            return self.list().get(name)

        def add(self, state) -> None:
            entry = normal({state.name: state.model_dump(mode="json")})
            self.transact(lambda sessions: {**sessions, **entry})

        def remove(self, name: str) -> None:
            self.transact(lambda sessions: {k: v for k, v in sessions.items() if k != name})

        # ---- gc_profile's own, each one step under the lock ------------------------------------------

        def remove_if(self, name: str, endpoint: str) -> bool:
            """Drop NAME only while it still names ENDPOINT (a release or a runtime gone: never a later
            runtime that took the name meanwhile). Returns whether it was dropped (never, while the sessions
            cannot be read: ps --repair rebuilds them without it)."""
            with self._writing() as view:
                entry = (view.sessions or {}).get(name)
                if entry is None or entry.get("endpoint") != endpoint:
                    return False
                self._commit(view, {k: v for k, v in view.sessions.items() if k != name})
                return True

        def update_if(self, name: str, endpoint: str | None = None, **fields):
            """Set FIELDS on NAME's session in one step, only while it names ENDPOINT (None: whatever it
            names). Returns the updated session, or None (no such session, or another runtime now)."""
            with self._writing() as view:
                if view.sessions is None:
                    self._refuse()
                entry = view.sessions.get(name)
                if entry is None or (endpoint is not None and entry.get("endpoint") != endpoint):
                    return None
                state = SessionState(**entry)
                for key, value in fields.items():
                    setattr(state, key, value)
                self._commit(view, {**view.sessions, **normal({name: state.model_dump(mode="json")})})
                return state

        def repair(self) -> str | None:
            """When the sessions cannot be read: set a sessions.gc.json that does not parse aside (as
            DAMAGED_NAME) and start again from the plain file (released endpoints left out), or from none.
            Returns what was done; None when they read fine (nothing to do)."""
            with self._writing() as view:
                if view.sessions is not None:
                    return None
                said = []
                if view.gc_state == "damaged":
                    os.replace(self.gc_path, self.gc_path.with_name(DAMAGED_NAME))
                    said.append(f"set {GC_NAME}, which does not parse, aside as {DAMAGED_NAME}")
                sessions = absorb({}, view.plain, _released)
                said.append(f"started again from {Path(self.path).name} ({len(sessions)} session(s))"
                            if view.plain is not None else "started again from no sessions")
                view.gc = None
                self._commit(view, sessions)
                return "; ".join(said)

        def diagnose(self) -> dict:
            """For doctor: where the sessions come from, and what is left around them."""
            view = self.view()
            folder = Path(self.path).parent
            return {"source": view.source, "readable": view.sessions is not None, "plain": view.plain_state,
                    "leftovers": [name for name in (*LEFTOVERS, DAMAGED_NAME) if (folder / name).exists()]}

        # ---- around the official CLI ----------------------------------------------------------------

        def begin_passthrough(self, *, require: bool) -> dict | None:
            """Before the official CLI runs: absorb and mirror. Returns the sessions it is handed (None when
            they cannot be read and `require` is false: nothing to protect, nothing written)."""
            with self._writing() as view:
                if view.sessions is None:
                    if require:
                        raise GcError("sessions_unreadable", f"gc_profile's copy of the sessions ({self.gc_path}) "
                                      "does not parse; the official CLI would read no sessions (and create a "
                                      "runtime for one it does not find), so it was not run.",
                                      hint="gc_profile ps --repair sets it aside and rebuilds the sessions from "
                                           "sessions.json, Colab's listing and the ledger; then retry.")
                    return None
                self._commit(view, view.sessions)
                return dict(view.sessions)

        def end_passthrough(self, handed: dict | None) -> dict:
            """After the official CLI ran: absorb what it added, mirror. Returns {"plain": ok|missing|damaged,
            "sessions": now (None: unreadable), "vanished": {name: entry}: sessions it was handed that are
            still gc_profile's but gone from its file}."""
            with self._writing() as view:
                answer = {"plain": view.plain_state, "sessions": view.sessions, "vanished": {}}
                if view.sessions is None:
                    return answer
                self._commit(view, view.sessions)
                if handed and view.plain is not None:
                    dropped = ({e.get("endpoint") for e in handed.values()}
                               - {e.get("endpoint") for e in view.plain.values()})
                    answer["vanished"] = {n: e for n, e in view.sessions.items() if e.get("endpoint") in dropped}
                return answer

    _CLASS.append(SafeStateStore)
    return SafeStateStore


_CLASS: list = []


@contextlib.contextmanager
def _timed(store):
    """The official CLI's lock not had within LOCK_TIMEOUT: gc_profile's lock_timeout."""
    import filelock

    try:
        yield
    except filelock.Timeout:
        raise GcError("lock_timeout", f"Another process holds {store.lock_path} for over {LOCK_TIMEOUT:.0f}s.",
                      hint="Wait for it to finish (an official CLI writing its sessions), then retry.") from None
