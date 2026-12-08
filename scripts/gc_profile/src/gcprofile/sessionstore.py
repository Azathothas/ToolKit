"""gc_profile's own copy of a profile's sessions, versioned, and the official CLI's plain file beside it.

Two files hold a profile's sessions, in the official CLI's config directory:

  sessions.json     the official CLI's ("plain"). It reads it as it is and rewrites it in place (truncate,
                    then write), and reads any damage as "no sessions". gc_profile keeps it a mirror of
                    its own copy, for the official CLI to read.
  sessions.gc.json  gc_profile's ("authoritative"): {"format", "generation", "sessions", "tombstones",
                    "base"}. Every write replaces it atomically (a temporary file, then a rename; retried
                    for up to WRITE_RETRY_SECONDS while Windows refuses one, then `sessions_write_failed`).
                    Nothing else writes it.

What a profile's sessions are is decided by content, never by a file's mtime:

  * The authoritative copy is the starting point (`sessions`).
  * The plain file is what the official CLI may have changed. Its changes are found by a three-way merge
    against `base`: what the plain file held when gc_profile last wrote it (`sessions` itself once that
    mirror write completed; while it is pending, `base` records what the plain file held before it). So
    the official CLI's own changes are taken (an added session, a refreshed token, a removed session, the
    last one included), on top of whatever gc_profile wrote meanwhile (a parallel `up` or `down`): an
    official-CLI change never undoes a newer gc_profile write (see merge()).
  * The official CLI updates a session by a read, a network call and a write-back keyed by name (its token
    refresh, its prune of sessions Colab no longer lists), which can land long after gc_profile released
    or replaced that runtime. `base` has no memory of that, so:
      - every endpoint that leaves gc_profile's sessions is kept as a tombstone (with when; at most
        TOMBSTONE_MAX, for TOMBSTONE_TTL), and an entry of the official CLI's with a tombstoned endpoint is
        never taken: a released runtime does not come back under its name, nor as a new session;
      - a removal, or a new runtime under an existing name, is taken only when that very name -> endpoint
        was handed to an official CLI whose journal (below) still exists: a prune or write-back of an
        older runtime never removes or overrides the one gc_profile put under the name since.
    gc_profile's own write of an endpoint (`adopt`) lifts its tombstone.
  * A plain file that is torn, blank, invalid or missing is "no change from the official CLI": the
    authoritative copy stands, and the next write mirrors it back.
  * Without a journal at all, a session that vanished from the plain file, or changed its runtime, stays
    (a stale name at worst; `ps` and the keep-alive confirm a runtime gone with Colab). Additions and
    refreshed tokens are taken either way.

The generation counts gc_profile's writes of its sessions (a write that changes nothing keeps it). It is
not what a merge decides by: it is reported (each journal records the one it was handed, `end_passthrough`
the one after), and a damaged authoritative copy is never rebuilt below the generation a journal holds.

Every gc_profile write, under the official CLI's own lock (sessions.json.lock), is three atomic steps:
(1) the authoritative copy with the new sessions, the next generation and `base` = what the plain file
holds now; (2) the plain file, mirrored from it (a rename too, which no reader can hold up under that
lock; if Windows still refuses it, an in-place write: the authoritative copy covers a torn one); (3) the
authoritative copy again, without `base` (left out when step 2 could not write at all: the next write
mirrors again). A kill between any two leaves files that read as the write finished (after 1 or 2) or not
begun (before 1), never as a loss. Each write also removes a sessions.json.bak (an older gc_profile may
recreate one; it holds tokens and is never read while the authoritative copy parses) and temporary files
of atomic writes older than TEMP_MAX_AGE (a killed writer's, with tokens).

The official CLI runs only inside gc_profile's pass-throughs (`colab --`, `ssh`, `proxy`), which can last
hours: no lock is held across them. Around each (upstream.exec_passthrough):
  before, under the lock: reconcile, refuse an unreadable store where the command may assign a runtime,
    write the plain file the official CLI will read, and leave a journal (sessions.passthroughs/<id>.json:
    this process, the official CLI's pid once it runs, the generation and the sessions (name -> endpoint)
    it was handed, and its command word alone, never its arguments);
  after, under the lock: reconcile again (the journal witnesses its changes), mirror, drop the journal.
  A torn plain file afterwards is "no change", unless the command was a known remover (`colab stop`):
  then each session it named is dropped only once Colab confirms its runtime gone; after a command that
  may assign, a listed runtime nobody accounts for is recorded unnamed (upstream.SessionsGuard).

Files from before this copy existed (sessions.json and its sessions.json.bak, no generation) are read
once (a migration) as legacy_union(): a name in both is the fresher token of one runtime, else the newer
file's, and a name only in the backup is kept only when the backup is the newer file; that is written as
generation 1, and the backup is removed. A damaged authoritative copy reads the same files the same way,
as a last resort.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .errors import GcError

FORMAT = 1
GC_NAME = "sessions.gc.json"
JOURNALS = "sessions.passthroughs"
LOCK_TIMEOUT = 60.0
# The official CLI's commands that remove sessions they name: a torn file after one is checked with Colab.
REMOVERS = frozenset({"stop"})
# Endpoints gc_profile released or replaced, kept in its copy so a stale write-back of one is never taken.
TOMBSTONE_TTL = timedelta(days=7)
TOMBSTONE_MAX = 1000
# How long a write of gc_profile's copy is retried while Windows refuses the rename (a scanner holds it).
WRITE_RETRY_SECONDS = 10.0
# A temporary file of an atomic write (it holds tokens) older than this is a leftover: swept.
TEMP_MAX_AGE = 300.0


def _expiry(entry: dict | None) -> datetime:
    value = (entry or {}).get("token_expires_at")
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        moment = None
    if moment is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def merge(base: dict, ours: dict, theirs: dict, *, removals: bool, tombstones=(), witness=None) -> dict:
    """Three-way: `ours` (gc_profile's sessions) with the official CLI's changes (`theirs` against `base`).

    `tombstones`: endpoints gc_profile released or replaced; an entry of the official CLI's with one of
    them is never taken (a stale write-back: it read the session before gc_profile let that runtime go).
    `witness(name, endpoint)`: whether a live journal handed the official CLI that entry (None: any); a
    removal, or a new runtime under a name, changes an entry of ours only when witnessed, and never
    without a journal at all (`removals` false).

    Per name: unchanged by the official CLI -> ours. Changed by it alone -> its version (a removal or a
    new runtime under the name only when witnessed; an addition or a refreshed token either way).
    Changed by both: a removal by it is taken only when ours is still the runtime it removed (gc_profile
    refreshed its token meanwhile); a session gc_profile removed comes back only as a new runtime under
    the name (the official CLI's auto-create); the same runtime on both sides keeps the fresher token; a
    new runtime under the name is taken only when ours is still the base's runtime (else gc_profile
    replaced it: its own stays).
    """
    def witnessed(name: str, entry: dict) -> bool:
        return removals and (witness is None or witness(name, entry.get("endpoint")))

    result = dict(ours)
    for name in set(base) | set(theirs):
        b, s, t = base.get(name), ours.get(name), theirs.get(name)
        if t == b or t == s:
            continue
        if t is not None and t.get("endpoint") in tombstones:
            continue  # a runtime gc_profile released or replaced: never back
        if s == b:
            if t is None:
                if witnessed(name, b):
                    result.pop(name, None)
            elif b is None or t.get("endpoint") == b.get("endpoint") or witnessed(name, b):
                result[name] = t
            continue
        if t is None:
            if s is not None and b is not None and s.get("endpoint") == b.get("endpoint") and witnessed(name, b):
                result.pop(name, None)
            continue
        if s is None:
            if b is None or t.get("endpoint") != b.get("endpoint"):
                result[name] = t
            continue
        if t.get("endpoint") == s.get("endpoint"):
            if _expiry(t) > _expiry(s):
                result[name] = t
            continue
        if b is not None and s.get("endpoint") == b.get("endpoint") and witnessed(name, b):
            result[name] = t
    return result


def legacy_union(plain: dict, backup: dict, *, backup_newer: bool) -> dict:
    """Files with no generation (read once, as a migration): a name in both is the fresher token of the
    same runtime, else the newer file's; a name only in the backup is kept only when the backup is the
    newer file (`backup_newer`: its mtime is later than the main file's), else it was stopped since."""
    result = {**plain, **backup} if backup_newer else dict(plain)
    for name in set(plain) & set(backup):
        p, b = plain[name], backup[name]
        if p.get("endpoint") == b.get("endpoint"):
            result[name] = p if _expiry(p) > _expiry(b) else b
        else:
            result[name] = b if backup_newer else p
    return result


def prune_tombstones(tombstones: dict, now: datetime | None = None) -> dict:
    """At most TOMBSTONE_MAX tombstones, none older than TOMBSTONE_TTL (newest kept)."""
    now = now or datetime.now(timezone.utc)
    kept = []
    for endpoint, at in tombstones.items():
        moment = _moment(at)
        if moment is not None and now - moment <= TOMBSTONE_TTL:
            kept.append((moment, endpoint, at))
    kept.sort(reverse=True)
    return {endpoint: at for _moment_, endpoint, at in kept[:TOMBSTONE_MAX]}


def _moment(value) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


class View:
    """What the files say, read under the lock."""

    def __init__(self):
        self.sessions: dict | None = None   # name -> SessionState as JSON; None: unreadable
        self.source = "none"                # gc, legacy, plain, backup, empty, none
        self.generation = 0
        self.gc: dict | None = None         # the authoritative copy, when it parses
        self.plain: dict | None = None      # the plain file's sessions, when it parses
        self.plain_state = "missing"        # ok, missing, damaged (torn, blank, invalid)
        self.witnessed = False              # a journal exists (an official CLI runs, or ran unreconciled)
        self.journals: list[dict] = []      # their contents ({} for one that does not parse)
        self.tombstones: dict = {}          # endpoint -> when gc_profile released or replaced it
        self.backup_beside = False          # a sessions.json.bak beside a sessions.gc.json

    def witness(self, name: str, endpoint: str | None) -> bool:
        """A live journal handed the official CLI NAME -> ENDPOINT (one from before handed entries were
        journalled, or that does not parse, witnesses any)."""
        for journal in self.journals:
            handed = journal.get("handed")
            if isinstance(handed, dict):
                if handed.get(name) == endpoint:
                    return True
            elif isinstance(journal.get("endpoints"), list):
                if endpoint in journal["endpoints"]:
                    return True
            else:
                return True
        return False


def store_class():
    """The store class (made once: it subclasses the official CLI's StateStore)."""
    if _CLASS:
        return _CLASS[0]
    from colab_cli.state import SessionState, StateStore

    from .fsutil import atomic_write, iso

    def normal(data) -> dict:
        """A sessions mapping as the official CLI would write it back; raises on what it would read as {}."""
        if not isinstance(data, dict):
            raise ValueError("not an object")
        return {key: SessionState(**value).model_dump(mode="json") for key, value in data.items()}

    def parse(content: str) -> dict:
        if not content or content.isspace():
            raise ValueError("empty")
        return normal(json.loads(content))

    def states(data: dict) -> dict:
        return {key: SessionState(**value) for key, value in data.items()}

    class SafeStateStore(StateStore):
        """colab_cli's StateStore, on gc_profile's versioned copy (see the module docstring)."""

        unreadable = False

        def __init__(self, path: str):
            super().__init__(path)
            folder = Path(self.path).parent
            self.gc_path = folder / GC_NAME
            self.backup_path = Path(self.path + ".bak")
            self.journal_dir = folder / JOURNALS

        # ---- reading -----------------------------------------------------------------------------

        def _read_text(self, path) -> str | None:
            try:
                with open(path, encoding="utf-8") as handle:
                    return handle.read()
            except FileNotFoundError:
                return None

        def _read_gc(self) -> tuple[dict | None, bool]:
            """(the authoritative copy, it exists). None when missing or damaged."""
            text = self._read_text(self.gc_path)
            if text is None:
                return None, False
            try:
                data = json.loads(text)
                if not isinstance(data, dict) or data.get("format") != FORMAT:
                    raise ValueError("not this format")
                gc = {"generation": int(data["generation"]), "sessions": normal(data["sessions"])}
                if data.get("base") is not None:
                    gc["base"] = normal(data["base"])
                tombstones = data.get("tombstones")
                gc["tombstones"] = ({str(k): str(v) for k, v in tombstones.items()}
                                    if isinstance(tombstones, dict) else {})
                return gc, True
            except Exception:  # noqa: BLE001 (damaged: the plain file and its backup decide)
                return None, True

        def journals(self) -> list[Path]:
            try:
                return sorted(self.journal_dir.glob("*.json"))
            except OSError:
                return []

        def _journal_contents(self) -> list[tuple[Path, dict]]:
            found = []
            for path in self.journals():
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    continue
                except Exception:  # noqa: BLE001 (torn: its writer died mid-write)
                    data = {}
                found.append((path, data if isinstance(data, dict) else {}))
            return found

        @staticmethod
        def _journal_alive(data: dict) -> bool:
            """Its gc_profile or its official CLI still runs (same pid, same start time)."""
            from .keepalive import same_process

            owners = [(data.get("pid"), data.get("pidStarted")), (data.get("child"), data.get("childStarted"))]
            return any(pid and same_process(pid, started) for pid, started in owners)

        @staticmethod
        def _mtime(path) -> float | None:
            try:
                return os.stat(path).st_mtime
            except OSError:
                return None

        def _view(self) -> View:
            view = View()
            view.journals = [data for _path, data in self._journal_contents()]
            view.witnessed = bool(view.journals)
            text = self._read_text(self.path)
            if text is not None:
                try:
                    view.plain, view.plain_state = parse(text), "ok"
                except Exception:  # noqa: BLE001 (torn, blank, invalid, or entries the official CLI refuses)
                    view.plain_state = "damaged"
            gc, gc_exists = self._read_gc()
            if gc is not None:
                view.gc, view.generation, view.source = gc, gc["generation"], "gc"
                view.tombstones = gc["tombstones"]
                view.backup_beside = self.backup_path.exists()  # never read: an older gc_profile's leftover
                view.sessions = gc["sessions"]
                if view.plain is not None:
                    view.sessions = merge(gc.get("base", gc["sessions"]), gc["sessions"], view.plain,
                                          removals=view.witnessed, tombstones=view.tombstones,
                                          witness=view.witness)
                return view
            # No authoritative copy that parses: its generation is never set back below one a journal holds.
            view.generation = max((j["generation"] for j in view.journals if isinstance(j.get("generation"), int)),
                                  default=0)
            # The backup only now: files from before the authoritative copy (a migration), or, as a last
            # resort, a damaged authoritative copy; either way it decides a difference only when it is newer.
            backup_text = self._read_text(self.backup_path)
            try:
                backup = parse(backup_text) if backup_text is not None else None
            except Exception:  # noqa: BLE001
                backup = None
            if view.plain is not None and backup is not None:
                plain_at, backup_at = self._mtime(self.path), self._mtime(self.backup_path)
                newer = plain_at is not None and backup_at is not None and backup_at > plain_at
                view.sessions, view.source = legacy_union(view.plain, backup, backup_newer=newer), "legacy"
            elif view.plain is not None:
                view.sessions, view.source = view.plain, "plain"
            elif backup is not None:
                view.sessions, view.source = backup, "backup"
            elif not gc_exists and backup_text is None and (text is None or not text.strip()):
                view.sessions, view.source = {}, "empty"  # nothing yet (the official CLI opens a new file a+)
            return view

        def view(self) -> View:
            with _timed(self), self._rwlock.read_lock(timeout=LOCK_TIMEOUT):
                return self._view()

        # ---- writing -----------------------------------------------------------------------------

        def _write_gc(self, data: dict) -> None:
            """Replace the authoritative copy; while Windows refuses the rename (a scanner or a sync client
            holds the file), retried for up to WRITE_RETRY_SECONDS. Failing: sessions_write_failed."""
            content = (json.dumps(data, indent=2) + "\n").encode("utf-8")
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

        def _write_plain(self, sessions: dict) -> bool:
            """Mirror `sessions` into the plain file; False when it could not be written at all (the
            authoritative copy keeps `base`, so the next write mirrors it again)."""
            content = json.dumps(sessions, indent=2)  # as the official CLI writes it
            try:
                try:
                    atomic_write(Path(self.path), content.encode("utf-8"), private=True)
                except PermissionError:
                    # Windows refused the rename (something outside gc_profile and the official CLI holds the
                    # file open): write it in place. A torn result reads as "no change"; ours is already saved.
                    with open(self.path, "w", encoding="utf-8") as handle:
                        handle.write(content)
                        handle.flush()
                        os.fsync(handle.fileno())
            except OSError as error:
                print(f"warn: could not write {self.path} ({type(error).__name__}); gc_profile's copy has the "
                      "sessions, and the next write mirrors them again", file=sys.stderr)
                return False
            return True

        def _commit(self, view: View, sessions: dict) -> int:
            """Make `sessions` what both files say (the three steps of the module docstring); returns the
            generation that says so. Every endpoint that leaves the sessions is tombstoned."""
            gc = view.gc
            before = dict(view.tombstones)
            present = {entry.get("endpoint") for entry in sessions.values()}
            left = ({entry.get("endpoint") for entry in (gc or {}).get("sessions", {}).values()}
                    | {entry.get("endpoint") for entry in (view.sessions or {}).values()}) - present
            tombstones = {endpoint: at for endpoint, at in before.items() if endpoint not in present}
            now = iso()
            for endpoint in left:
                if endpoint:
                    tombstones.setdefault(endpoint, now)
            if gc is not None and gc["sessions"] == sessions and "base" not in gc and tombstones == before:
                if view.plain != sessions:
                    self._write_plain(sessions)  # a torn, lagging or changed plain file: mirror it again
                self._settle(view)
                return view.generation
            tombstones = prune_tombstones(tombstones)
            generation = view.generation + (0 if gc is not None and gc["sessions"] == sessions else 1)
            record = {"format": FORMAT, "generation": generation, "sessions": sessions}
            if tombstones:
                record["tombstones"] = tombstones
            self._write_gc({**record, "base": view.plain if view.plain is not None else {}})
            if self._write_plain(sessions):
                try:
                    self._write_gc(record)
                except GcError as error:
                    # The change is made (step 1 holds it, `base` pending reads as finished): only the
                    # clean-up step failed, which the next write repeats. Not a failure of this change.
                    print(f"warn: {error.message}", file=sys.stderr)
            self._settle(view)
            return generation

        def _settle(self, view: View) -> None:
            """After a commit: the old backup goes (sessions.gc.json exists now: it is never read again, and
            it holds tokens), and so do leftover temporary files and journals of processes that are gone."""
            with contextlib.suppress(OSError):
                self.backup_path.unlink(missing_ok=True)
            self._sweep_temps()
            self._sweep(view)

        def _sweep_temps(self) -> None:
            """Temporary files of atomic writes (`.sessions*.tmp`, with tokens in them) that a killed writer
            left: older than TEMP_MAX_AGE, none is still being written."""
            now = time.time()
            try:
                leftovers = list(Path(self.path).parent.glob(".sessions*.tmp"))
            except OSError:
                return
            for path in leftovers:
                try:
                    if now - path.stat().st_mtime > TEMP_MAX_AGE:
                        path.unlink()
                except OSError:
                    pass

        def _sweep(self, view: View) -> None:
            """Journals whose gc_profile and official CLI are both gone: what they witnessed is merged now."""
            if not view.witnessed:
                return
            for path, data in self._journal_contents():
                if not self._journal_alive(data):
                    path.unlink(missing_ok=True)

        def _refuse(self) -> None:
            raise GcError("sessions_unreadable", f"{self.path} (and gc_profile's copy, {self.gc_path.name}) does "
                          "not parse; refusing to write over the sessions it may still hold.",
                          hint="Fix or remove the file (gc_profile ps --repair rebuilds sessions from the "
                               "listing and the ledger), then retry.")

        @contextlib.contextmanager
        def _writing(self):
            with _timed(self), self._rwlock.write_lock(timeout=LOCK_TIMEOUT):
                yield self._view()

        def transact(self, change=None) -> dict:
            """Apply `change` (sessions -> sessions; None: just reconcile and mirror) under the lock."""
            with self._writing() as view:
                if view.sessions is None:
                    self._refuse()
                sessions = change(dict(view.sessions)) if change else dict(view.sessions)
                self._commit(view, sessions)
                return sessions

        # ---- the official CLI's API, on this store --------------------------------------------------

        def sessions_or_none(self) -> dict | None:
            """The sessions ({} when there are none yet); None when no copy parses (unknown, not "none")."""
            view = self.view()
            return None if view.sessions is None else states(view.sessions)

        def list(self):
            found = self.sessions_or_none()
            self.unreadable = found is None
            return found or {}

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
            runtime that took the name meanwhile). Returns whether it was dropped."""
            dropped = []

            def change(sessions: dict) -> dict:
                entry = sessions.get(name)
                if entry is None or entry.get("endpoint") != endpoint:
                    return sessions
                dropped.append(name)
                return {k: v for k, v in sessions.items() if k != name}

            self.transact(change)
            return bool(dropped)

        def update_if(self, name: str, endpoint: str | None = None, **fields):
            """Set FIELDS on NAME's session in one step, only while it names ENDPOINT (None: whatever it
            names). Returns the updated session, or None (no such session, or another runtime now)."""
            updated = []

            def change(sessions: dict) -> dict:
                entry = sessions.get(name)
                if entry is None or (endpoint is not None and entry.get("endpoint") != endpoint):
                    return sessions
                state = SessionState(**entry)
                for key, value in fields.items():
                    setattr(state, key, value)
                updated.append(state)
                return {**sessions, **normal({name: state.model_dump(mode="json")})}

            self.transact(change)
            return updated[0] if updated else None

        def tombstones(self) -> set:
            """Endpoints gc_profile released or replaced (within TOMBSTONE_TTL)."""
            return set(self.view().tombstones)

        def readable(self) -> bool:
            return self.sessions_or_none() is not None

        def generation(self) -> int:
            return self.view().generation

        def diagnose(self) -> dict:
            """For doctor: where the sessions come from, and what is left around them."""
            view = self.view()
            live = stale = 0
            for _path, data in self._journal_contents():
                if self._journal_alive(data):
                    live += 1
                else:
                    stale += 1
            return {"source": view.source, "generation": view.generation, "readable": view.sessions is not None,
                    "plain": view.plain_state, "pendingBase": bool(view.gc and "base" in view.gc),
                    "journals": {"live": live, "stale": stale}, "backupBeside": view.backup_beside,
                    "tombstones": len(view.tombstones)}

        # ---- around the official CLI ----------------------------------------------------------------

        def begin_passthrough(self, words: list[str], *, require: bool) -> dict | None:
            """Before the official CLI runs: reconcile, mirror, journal. Returns the journal (None when the
            sessions cannot be read and `require` is false: nothing to protect, nothing written)."""
            from .upstream import MAY_ASSIGN, command_word

            with self._writing() as view:
                if view.sessions is None:
                    if require:
                        raise GcError("sessions_unreadable", f"{self.path} (and gc_profile's copy) does not parse; "
                                      "the official CLI would read it as no sessions (and create a runtime for one "
                                      "it does not find), so it was not run.",
                                      hint="Fix or remove the file (gc_profile ps --repair rebuilds sessions from "
                                           "the listing and the ledger), then retry.")
                    return None
                generation = self._commit(view, dict(view.sessions))
                from .fsutil import ensure_private_dir
                from .keepalive import process_started

                command = command_word(list(words))
                # Only the command word: the rest may be code, paths or a token, and a journal is no log.
                journal = {"id": uuid.uuid4().hex, "pid": os.getpid(), "pidStarted": process_started(os.getpid()),
                           "generation": generation, "command": command, "mayAssign": command in MAY_ASSIGN,
                           "remover": command in REMOVERS, "startedAt": iso(),
                           "endpoints": sorted({s.get("endpoint") for s in view.sessions.values()}),
                           "handed": {name: s.get("endpoint") for name, s in view.sessions.items()},
                           "plainWas": view.plain_state}
                ensure_private_dir(self.journal_dir)
                self._write_journal(journal)
                return journal

        def _journal_path(self, journal: dict) -> Path:
            return self.journal_dir / f"{journal['id']}.json"

        def _write_journal(self, journal: dict) -> None:
            atomic_write(self._journal_path(journal), json.dumps(journal).encode("utf-8"), private=True)

        def note_child(self, journal: dict | None, pid: int) -> None:
            """The official CLI's own pid: its journal witnesses for it while it runs, even past this process."""
            if journal is None:
                return
            from .keepalive import process_started

            journal.update(child=pid, childStarted=process_started(pid))
            with contextlib.suppress(OSError):
                self._write_journal(journal)

        def end_passthrough(self, journal: dict | None) -> dict:
            """After the official CLI ran: reconcile with its changes, mirror, drop the journal.
            Returns {"plain": ok|missing|damaged, "generation": before -> now, "sessions": {...}}."""
            with self._writing() as view:
                answer = {"plain": view.plain_state, "handed": (journal or {}).get("generation"),
                          "generation": view.generation, "source": view.source}
                if view.sessions is not None:
                    answer["generation"] = self._commit(view, dict(view.sessions))
                    answer["sessions"] = view.sessions
                if journal is not None:
                    self._journal_path(journal).unlink(missing_ok=True)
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
