"""gc_profile's own copy of a profile's sessions, versioned, and the official CLI's plain file beside it.

Two files hold a profile's sessions, in the official CLI's config directory:

  sessions.json     the official CLI's ("plain"). It reads it as it is and rewrites it in place (truncate,
                    then write), and reads any damage as "no sessions". gc_profile keeps it a mirror of
                    its own copy, for the official CLI to read.
  sessions.gc.json  gc_profile's ("authoritative"): {"format", "generation", "sessions", "base"}. Every
                    write replaces it atomically (a temporary file, then a rename; retried while Windows
                    refuses one), and every write increments its generation. Nothing else writes it.

What a profile's sessions are is decided by content and by the generation, never by a file's mtime:

  * The authoritative copy is the starting point (`sessions`).
  * The plain file is what the official CLI may have changed. Its changes are found by a three-way merge
    against `base`: what the plain file held when gc_profile last wrote it (`sessions` itself once that
    mirror write completed; while it is pending, `base` records what the plain file held before it). So
    the official CLI's own changes are taken (an added session, a refreshed token, a removed session, the
    last one included), on top of whatever gc_profile wrote meanwhile (a parallel `up` or `down`): an
    official-CLI change never undoes a newer gc_profile write (see merge()).
  * A plain file that is torn, blank, invalid or missing is "no change from the official CLI": the
    authoritative copy stands, and the next write mirrors it back.
  * A removal is taken only with a witness: a pass-through journal (below) of an official CLI that runs,
    or ran and was never reconciled (its gc_profile was killed). A session that vanished from the plain
    file with no official CLI to explain it stays (a stale name at worst; `ps` and the keep-alive confirm
    a runtime gone with Colab). Additions and refreshed tokens are taken either way.

Every gc_profile write, under the official CLI's own lock (sessions.json.lock), is three atomic steps:
(1) the authoritative copy with the new sessions, the next generation and `base` = what the plain file
holds now; (2) the plain file, mirrored from it (a rename too, which no reader can hold up under that
lock; if Windows still refuses it, an in-place write: the authoritative copy covers a torn one); (3) the
authoritative copy again, without `base`. A kill between any two leaves files that read as the write
finished (after 1 or 2) or not begun (before 1), never as a loss.

The official CLI runs only inside gc_profile's pass-throughs (`colab --`, `ssh`, `proxy`), which can last
hours: no lock is held across them. Around each (upstream.exec_passthrough):
  before, under the lock: reconcile, refuse an unreadable store where the command may assign a runtime,
    write the plain file the official CLI will read, and leave a journal (sessions.passthroughs/<id>.json:
    this process, the official CLI's pid once it runs, the generation it was handed);
  after, under the lock: reconcile again (the journal witnesses its removals), mirror, drop the journal.
  A torn plain file afterwards is "no change", unless the command was a known remover (`colab stop`):
  then each session it named is dropped only once Colab confirms its runtime gone.

Files from before this copy existed (sessions.json and its sessions.json.bak, no generation) are read
once as their union (a name in both: the fresher token of one runtime, else the backup's, which was
gc_profile's own last intent), written as generation 1, and the backup is removed.
"""

from __future__ import annotations

import contextlib
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .errors import GcError

FORMAT = 1
GC_NAME = "sessions.gc.json"
JOURNALS = "sessions.passthroughs"
LOCK_TIMEOUT = 60.0
# The official CLI's commands that remove sessions they name: a torn file after one is checked with Colab.
REMOVERS = frozenset({"stop"})


def _expiry(entry: dict | None) -> datetime:
    value = (entry or {}).get("token_expires_at")
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        moment = None
    if moment is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def merge(base: dict, ours: dict, theirs: dict, *, removals: bool) -> dict:
    """Three-way: `ours` (gc_profile's sessions) with the official CLI's changes (`theirs` against `base`).

    Per name: unchanged by the official CLI -> ours. Changed by it alone -> its version (a removal only when
    `removals`: witnessed). Changed by both: a removal by it is taken only when ours is still the runtime it
    removed (gc_profile refreshed its token meanwhile); a session gc_profile removed comes back only as a new
    runtime under the name (the official CLI's auto-create); the same runtime on both sides keeps the fresher
    token; a new runtime under the name is taken only when ours is still the base's runtime (else gc_profile
    replaced it: its own stays).
    """
    result = dict(ours)
    for name in set(base) | set(theirs):
        b, s, t = base.get(name), ours.get(name), theirs.get(name)
        if t == b or t == s:
            continue
        if s == b:
            if t is not None:
                result[name] = t
            elif removals:
                result.pop(name, None)
            continue
        if t is None:
            if removals and s is not None and b is not None and s.get("endpoint") == b.get("endpoint"):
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
        if b is not None and s.get("endpoint") == b.get("endpoint"):
            result[name] = t
    return result


def legacy_union(plain: dict, backup: dict) -> dict:
    """Files with no generation: every name either holds (never lose one); a name in both is the fresher
    token of the same runtime, else the backup's (written before the main file: gc_profile's last intent)."""
    result = {**plain, **backup}
    for name in set(plain) & set(backup):
        p, b = plain[name], backup[name]
        if p.get("endpoint") == b.get("endpoint") and _expiry(p) > _expiry(b):
            result[name] = p
    return result


class View:
    """What the files say, read under the lock."""

    def __init__(self):
        self.sessions: dict | None = None   # name -> SessionState as JSON; None: unreadable
        self.source = "none"                # gc, legacy, plain, backup, empty, none
        self.generation = 0
        self.gc: dict | None = None         # the authoritative copy, when it parses
        self.plain: dict | None = None      # the plain file's sessions, when it parses
        self.plain_state = "missing"        # ok, missing, damaged (torn, blank, invalid)
        self.witnessed = False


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
                return gc, True
            except Exception:  # noqa: BLE001 (damaged: the plain file and its backup decide)
                return None, True

        def journals(self) -> list[Path]:
            try:
                return sorted(self.journal_dir.glob("*.json"))
            except OSError:
                return []

        def _view(self) -> View:
            view = View()
            view.witnessed = bool(self.journals())
            text = self._read_text(self.path)
            if text is not None:
                try:
                    view.plain, view.plain_state = parse(text), "ok"
                except Exception:  # noqa: BLE001 (torn, blank, invalid, or entries the official CLI refuses)
                    view.plain_state = "damaged"
            gc, gc_exists = self._read_gc()
            if gc is not None:
                view.gc, view.generation, view.source = gc, gc["generation"], "gc"
                view.sessions = gc["sessions"]
                if view.plain is not None:
                    view.sessions = merge(gc.get("base", gc["sessions"]), gc["sessions"], view.plain,
                                          removals=view.witnessed)
                return view
            backup_text = self._read_text(self.backup_path)
            try:
                backup = parse(backup_text) if backup_text is not None else None
            except Exception:  # noqa: BLE001
                backup = None
            if view.plain is not None and backup is not None:
                view.sessions, view.source = legacy_union(view.plain, backup), "legacy"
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
            atomic_write(self.gc_path, (json.dumps(data, indent=2) + "\n").encode("utf-8"), private=True)

        def _write_plain(self, sessions: dict) -> None:
            content = json.dumps(sessions, indent=2)  # as the official CLI writes it
            try:
                atomic_write(Path(self.path), content.encode("utf-8"), private=True)
            except PermissionError:
                # Windows refused the rename (something outside gc_profile and the official CLI holds the
                # file open): write it in place. A torn result reads as "no change"; ours is already saved.
                with open(self.path, "w", encoding="utf-8") as handle:
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())

        def _commit(self, view: View, sessions: dict) -> int:
            """Make `sessions` what both files say (the three steps of the module docstring); returns the
            generation that says so."""
            gc = view.gc
            if gc is not None and gc["sessions"] == sessions and "base" not in gc:
                if view.plain != sessions:
                    self._write_plain(sessions)  # a torn, lagging or changed plain file: mirror it again
                self._sweep(view)
                return view.generation
            generation = view.generation + (0 if gc is not None and gc["sessions"] == sessions else 1)
            self._write_gc({"format": FORMAT, "generation": generation, "sessions": sessions,
                            "base": view.plain if view.plain is not None else {}})
            self._write_plain(sessions)
            self._write_gc({"format": FORMAT, "generation": generation, "sessions": sessions})
            if view.source != "gc":
                self.backup_path.unlink(missing_ok=True)  # read into generation 1: never read again
            self._sweep(view)
            return generation

        def _sweep(self, view: View) -> None:
            """Journals whose gc_profile and official CLI are both gone: what they witnessed is merged now."""
            if not view.witnessed:
                return
            from .keepalive import same_process

            for path in self.journals():
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    continue
                except Exception:  # noqa: BLE001 (torn: its writer died mid-write)
                    data = {}
                owners = [(data.get("pid"), data.get("pidStarted")), (data.get("child"), data.get("childStarted"))]
                if not any(pid and same_process(pid, started) for pid, started in owners):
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

        def readable(self) -> bool:
            return self.sessions_or_none() is not None

        def generation(self) -> int:
            return self.view().generation

        # ---- around the official CLI ----------------------------------------------------------------

        def begin_passthrough(self, words: list[str], *, require: bool) -> dict | None:
            """Before the official CLI runs: reconcile, mirror, journal. Returns the journal (None when the
            sessions cannot be read and `require` is false: nothing to protect, nothing written)."""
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
                from .fsutil import ensure_private_dir, iso
                from .keepalive import process_started

                journal = {"id": uuid.uuid4().hex, "pid": os.getpid(), "pidStarted": process_started(os.getpid()),
                           "generation": generation, "words": list(words)[:8], "startedAt": iso(),
                           "endpoints": sorted({s.get("endpoint") for s in view.sessions.values()}),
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
