# SPDX-License-Identifier: 0BSD
"""Profile-local conversation limits shared by the command and serving processes."""

import logging
import math
import re
import secrets
import sqlite3
import threading
import time
from contextlib import closing, contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime, timezone
from time import monotonic

from filelock import Timeout

from .profile_locks import FileLock
from .profile_paths import make_directory
from .errors import BridgeError, ValidationError

log = logging.getLogger("dot_bridge.gateway_share")

# Set only after a configured bearer authenticates, for the duration of its HTTP request.
request_client = ContextVar("gateway_client", default=None)

ACTIVE = 180
RETURN = 900
REST = 60
# A request that waits for a place gives a sign of life this often. Without one it holds nobody up any more.
BEAT = 3
SILENT = 10
# A slow disk and many waiting requests in two gateways: so long one of them waits for its turn at the file.
LOCK_S = 30
CODEX = ("codex", "all")  # The conversations on Codex credits, over all accounts of a pool.


def timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def expiry(value):
    if value is None:
        return None
    try:
        date = datetime.fromisoformat(value)
        if date.tzinfo and date.timestamp() > time.time():
            return date.timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    raise ValidationError("Use a future ISO 8601 time with a UTC offset for --until.")


def valid_name(name):
    return isinstance(name, str) and re.fullmatch(r"[\w.-]{1,128}", name, re.ASCII) is not None


class ShareLimit(BridgeError):
    code = "gateway_share_limit"
    # In a pool: every account at which the conversation waits for a place.
    accounts = frozenset()
    conversation = ""

    def __init__(self, kind, name, maximum, until, retry_at, now, *, oversized=False):
        self.kind = kind
        if oversized:
            retry_at = until
        closed = (maximum == 0 or oversized) and (until is None or kind == "codex")
        self.retry_after = None if closed else max(1, math.ceil(retry_at - now))
        self.fields = {
            kind: name,
            "max": maximum,
            "until": timestamp(until) if until else None,
            "retry_at": timestamp(now + self.retry_after) if self.retry_after else None,
        }
        whose = "Codex credits have" if kind == "codex" else f"{kind.capitalize()} {name} has"
        message = f"{whose} a limit of {maximum} conversations until {self.fields['until'] or 'changed'}."
        if oversized:
            message += " Send a smaller batch."
        elif closed:
            message += " Ask the gateway operator to open new conversations."
        if not closed:
            message += f" Retry at {self.fields['retry_at']}."
        super().__init__(message)

    def next_opening(self):
        """Seconds before a place may open. An indefinite closure has no known opening."""
        return self.retry_after or math.inf


class Shares:
    def __init__(self, home):
        self.home = home
        self._guard, self._writer = threading.Lock(), threading.Lock()
        self._lease = None  # The locked file that says to every other gateway: this process lives.
        self._over = {}  # Turns that ended while the file could not be written.

    @property
    def path(self):
        # Looked up when a limit is read or set. A gateway needs no home to start.
        return self.home / ".dot_bridge" / "gateway-shares.sqlite3"

    def _available(self):
        """False when this home has no limits and cannot store any. A turn needs no limit file."""
        if not self.path.exists():
            try:
                make_directory(self.path.parent, parents=True, exist_ok=True)
                self.path.touch(mode=0o600)
            except OSError:
                return False
        return True

    @contextmanager
    def transaction(self):
        # SQLite serves its waiters in no order. The threads of one gateway queue here, so only one of them competes.
        if not self._writer.acquire(timeout=LOCK_S):
            raise BridgeError(
                "Another request on this gateway holds the conversation share lock. Retry after it finishes."
            )
        try:
            make_directory(self.path.parent, parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=LOCK_S)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS limits (kind TEXT, name TEXT, maximum INTEGER, until REAL, PRIMARY KEY(kind,name))"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS visits (kind TEXT, name TEXT, conversation TEXT, seen REAL, PRIMARY KEY(kind,name,conversation))"
                )
                db.execute("CREATE INDEX IF NOT EXISTS visits_seen ON visits(seen)")
                # The clock of the computer, which all its processes share and nobody sets back.
                db.execute(
                    "CREATE TABLE IF NOT EXISTS queue (kind TEXT, name TEXT, conversation TEXT, since REAL, beat REAL, "
                    "PRIMARY KEY(kind,name,conversation))"
                )
                # A turn that runs on Codex credits, and the gateway that serves it.
                db.execute("CREATE TABLE IF NOT EXISTS running (run TEXT PRIMARY KEY, conversation TEXT, holder TEXT)")
                yield db
        except sqlite3.Error as exc:
            # Extended result codes carry the primary result in the low byte.
            primary = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            if primary in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                message = "The gateway share database is locked. Retry after the lock is released."
            elif primary == sqlite3.SQLITE_FULL:
                message = "The gateway share database reached a storage limit. Make space available for it."
            elif primary == sqlite3.SQLITE_READONLY:
                message = "The gateway share database is read-only. Restore writable access to the share storage."
            else:
                message = "Cannot read or update gateway conversation shares. Check the share database."
            raise BridgeError(message) from exc
        except OSError as exc:
            raise BridgeError(
                "Cannot access gateway conversation shares. Check access to the profile directory."
            ) from exc
        finally:
            self._writer.release()

    def _holder(self):
        """The name of this process in the table. Its file stays locked until the process ends, in any way."""
        with self._guard:
            if self._lease is None:
                make_directory(self.path.parent, parents=True, exist_ok=True)
                name = "gateway-run-" + secrets.token_hex(8)
                lease = FileLock(str(self.path.parent / (name + ".lock")), thread_local=False)
                try:
                    lease.acquire(timeout=5)
                except (OSError, Timeout) as exc:
                    raise BridgeError("Cannot read or update gateway conversation shares.") from exc
                self._lease = name, lease
            return self._lease[0]

    def _lives(self, holder):
        if self._lease and holder == self._lease[0]:
            return True
        file = self.path.parent / (holder + ".lock")
        if not file.exists():
            return False
        try:
            with FileLock(str(file), timeout=0):
                pass
        except (OSError, Timeout):
            return True
        with suppress(OSError):
            file.unlink(missing_ok=True)
        return False

    def close(self):
        """The turns of this process are over. Another gateway sees at once that it is gone."""
        with self._guard:
            lease, self._lease = self._lease, None
        if lease:
            lease[1].release()
            with suppress(OSError):
                (self.path.parent / (lease[0] + ".lock")).unlink(missing_ok=True)

    def _refresh(self, db, now):
        """A place lasts as long as its turn runs, whatever the clock does. All other times count from now at the latest."""
        ended = self._over.copy()
        for run, rest in ended.items():
            self._end(db, run, rest, now)
        db.execute(
            "UPDATE visits SET seen=? WHERE kind=? AND name=? AND conversation IN (SELECT conversation FROM running)",
            (now, *CODEX),
        )
        for (holder,) in db.execute("SELECT DISTINCT holder FROM running").fetchall():
            if not self._lives(holder):
                # Nobody reads its turns now. Their clients have the usual time to come back.
                db.execute("DELETE FROM running WHERE holder=?", (holder,))
        db.execute("UPDATE visits SET seen=? WHERE seen>?", (now, now))
        return ended

    @staticmethod
    def _end(db, run, rest, now):
        row = db.execute("SELECT conversation FROM running WHERE run=?", (run,)).fetchone()
        if not row:
            return
        db.execute("DELETE FROM running WHERE run=?", (run,))
        if not db.execute("SELECT 1 FROM running WHERE conversation=?", row).fetchone():
            seen = now - RETURN + REST if rest else now
            db.execute("UPDATE visits SET seen=? WHERE kind=? AND name=? AND conversation=?", (seen, *CODEX, *row))

    def end(self, run, rest):
        """This turn is over. `rest`: it has answered, so its place is free a minute later without a next message."""
        self._over[run] = rest
        try:
            with self.transaction() as db:
                self._end(db, run, rest, time.time())
        except BridgeError:
            log.warning("the end of a turn is not written yet; the next request writes it")
            return
        self._over.pop(run, None)

    def set(self, kind, name, maximum, until):
        if type(maximum) is not int or not 0 <= maximum < 2**63:
            raise ValidationError("Use a nonnegative whole number for --max.")
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO limits VALUES(?,?,?,?)", (kind, name, maximum, until))

    def remove(self, kind, name):
        with self.transaction() as db:
            db.execute("DELETE FROM limits WHERE kind=? AND name=?", (kind, name))

    def list(self):
        with self.transaction() as db:
            rows = db.execute("SELECT * FROM limits WHERE until IS NULL OR until>? ORDER BY kind,name", (time.time(),))
            return [{kind: name, "max": n, "until": timestamp(end) if end else None} for kind, name, n, end in rows]

    def closed(self, kind, name):
        """The refusal of a place count of zero, None if this one takes new conversations. A read only."""
        if not self.path.exists():
            return None
        with self.transaction() as db:
            now = time.time()
            row = db.execute(
                "SELECT until FROM limits WHERE kind=? AND name=? AND maximum=0 AND (until IS NULL OR until>?)",
                (kind, name, now),
            ).fetchone()
        return ShareLimit(kind, name, 0, row[0], row[0] or now + 60, now) if row else None

    def wait(self, subjects, conversation, since):
        """This conversation waits for a place at one of these. Repeat it as a sign of life.

        Returns since when it waits, and the mark of this sign. A client whose gateway ended keeps its rank, if it asks
        the next one before its last sign of life is too old."""
        with self.transaction() as db:
            now = monotonic()
            [(before,)] = db.execute(
                "SELECT min(since) FROM queue WHERE conversation=? AND beat>=? AND beat<=?",
                (conversation, now - SILENT, now + 1),
            )
            since = since if before is None else min(before, since)
            db.execute(
                "DELETE FROM queue WHERE conversation=? OR beat<? OR beat>?", (conversation, now - SILENT, now + 1)
            )
            for subject in subjects:
                db.execute("INSERT OR REPLACE INTO queue VALUES(?,?,?,?,?)", (*subject, conversation, since, now))
        return since, now

    def stop_waiting(self, conversation, mark):
        """The client left. If it waits at another gateway already, a newer sign of life is there and stays."""
        with self.transaction() as db:
            db.execute("DELETE FROM queue WHERE conversation=? AND beat=?", (conversation, mark))

    @staticmethod
    def _ahead(db, subject, conversation):
        """How many conversations have waited longer than this one for a place there, and still do."""
        now = monotonic()
        rows = db.execute(
            "SELECT conversation,since FROM queue WHERE kind=? AND name=? AND beat>=? AND beat<=?",
            (*subject, now - SILENT, now + 1),
        ).fetchall()
        mine = next((since for name, since in rows if name == conversation), math.inf)
        return sum(since < mine for name, since in rows if name != conversation)

    def leave(self, subject, conversation):
        """The conversation goes on somewhere else, so its place here is free at once."""
        with self.transaction() as db:
            db.execute("DELETE FROM visits WHERE kind=? AND name=? AND conversation=?", (*subject, conversation))

    def admit(self, subjects, conversation, *, run=None, now=None, require_open_account=False):
        """`run`: the turn that takes a place on Codex credits. It holds the place until `end`."""
        try:
            self.admit_many(subjects, [conversation], run=run, now=now, require_open_account=require_open_account)
        except ShareLimit as exc:
            exc.conversation = conversation
            raise

    def admit_many(self, subjects, conversations, *, run=None, now=None, require_open_account=False):
        if not self._available() and CODEX not in subjects:
            return
        holder = self._holder() if run else None
        refusal = None
        with self.transaction() as db:
            now = time.time() if now is None else now
            ended = self._refresh(db, now)
            # A refusal takes back every place of this batch. What `_refresh` found out stays: else each refused try
            # would renew the place of a dead gateway, or of a clock that went back.
            db.execute("SAVEPOINT places")
            try:
                self._take(db, subjects, conversations, now, require_open_account)
                if run:
                    [conversation] = conversations
                    db.execute("INSERT OR REPLACE INTO running VALUES(?,?,?)", (run, conversation, holder))
            except ShareLimit as exc:
                db.execute("ROLLBACK TO places")
                refusal = exc
        # Forget deferred ends only after the transaction has committed.
        for finished in ended:
            self._over.pop(finished, None)
        if refusal:
            raise refusal

    def _take(self, db, subjects, conversations, now, require_open_account):
        db.execute("DELETE FROM visits WHERE seen<=?", (now - RETURN,))
        conversations = tuple(dict.fromkeys(conversations))
        for subject in subjects:
            # Every return in this batch takes its place before we count room for new visits.
            new = []
            for conversation in conversations:
                updated = db.execute(
                    "UPDATE visits SET seen=? WHERE kind=? AND name=? AND conversation=?",
                    (now, *subject, conversation),
                )
                if not updated.rowcount:
                    new.append(conversation)
            row = db.execute(
                "SELECT maximum,until FROM limits WHERE kind=? AND name=? AND (until IS NULL OR until>?)",
                (*subject, now),
            ).fetchone()
            if require_open_account and subject[0] == "account" and row and row[0] == 0:
                # Only a worker continuing here may renew its visit after the operator closes this account.
                raise ShareLimit(*subject, 0, row[1], row[1] or now, now)
            capped = tuple(subject) == CODEX
            if capped and not row:
                row = (0, None)  # Closed until the operator names a number.
            # A long command must not make room for one more here. The number protects small windows.
            held = RETURN if capped else ACTIVE
            for index, conversation in enumerate(new):
                if row:
                    maximum, until = row
                    active = db.execute(
                        "SELECT seen FROM visits WHERE kind=? AND name=? AND seen>? ORDER BY seen DESC",
                        (*subject, now - held),
                    ).fetchall()
                    # A free place belongs to those who have waited longer, also in another process.
                    ahead = self._ahead(db, subject, conversation) if len(active) < maximum else 0
                    if maximum == 0 or len(active) + ahead >= maximum:
                        if maximum == 0 or len(conversations) > maximum:
                            retry = until or now
                        elif len(active) >= maximum:
                            # Earlier members of the batch already count in active. All remaining ones must fit.
                            remaining = len(new) - index
                            retry = active[maximum - remaining][0] + held
                        else:
                            retry = now + SILENT
                        if capped:
                            # A place can be free long before its last possible moment. Clients wait as told.
                            retry = min(retry, now + REST)
                        raise ShareLimit(
                            *subject,
                            maximum,
                            until,
                            min(retry, until) if until else retry,
                            now,
                            oversized=0 < maximum < len(conversations),
                        )
                db.execute("INSERT OR REPLACE INTO visits VALUES(?,?,?,?)", (*subject, conversation, now))
                db.execute("DELETE FROM queue WHERE kind=? AND name=? AND conversation=?", (*subject, conversation))
        # Admission succeeded for every subject. Release reservations at alternative accounts too.
        db.executemany("DELETE FROM queue WHERE conversation=?", ((c,) for c in conversations))


def command(home, args):
    shares = Shares(home)
    op = args.registration
    if op not in ("list", "set", "remove"):
        raise ValidationError("Choose gateway share set, list or remove.")
    if op == "list":
        if args.codex or any(x is not None for x in (args.client, args.account, args.maximum, args.until)):
            raise ValidationError("gateway share list takes no share options.")
    else:
        kind, name = ("account", args.account) if args.account is not None else ("client", args.client)
        if args.codex:
            kind, name = CODEX
        if not valid_name(name):
            raise ValidationError("Select a token or pool member with --client NAME or --account NAME, or --codex.")
        if op == "set":
            shares.set(kind, name, args.maximum, expiry(args.until))
        else:
            if args.maximum is not None or args.until is not None:
                raise ValidationError("--max and --until require gateway share set.")
            shares.remove(kind, name)
    result = {"shares": shares.list()}
    if op == "set" and args.codex and args.maximum == 0:
        result["message"] = (
            "New Codex conversations are closed while this limit is zero. Running turns can finish. "
            "An existing conversation can continue while it holds a place."
        )
    return result
