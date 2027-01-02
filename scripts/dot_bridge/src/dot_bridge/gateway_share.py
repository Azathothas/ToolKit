# SPDX-License-Identifier: 0BSD
"""Profile-local conversation limits shared by the command and serving processes."""

import errno
import hashlib
import json
import logging
import mmap
import os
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

# Set once by the process that serves: after a crash nobody knows who may pay. Then no account spends anything here.
nobody_pays = None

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
        self.policies = {(kind, name): (maximum, self.fields["until"])}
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


def slots_full(exc):
    """Each account serves only so many at once here. Such a slot opens like a place, so a message waits for it.

    It names no conversation: the queue for places is the one of all gateways, and another one can have free slots."""
    now = time.time()
    full = ShareLimit(*CODEX, exc.slots, None, now + 60, now)
    full.policies = {}
    option = getattr(exc, "option", "--pool-slots")
    full.args = (f"Every slot for Codex credits is at work ({exc.slots}, set by {option}).",)
    return full


class AccountPaused(ShareLimit):
    before_dispatch = True

    def __init__(self, name, until, now):
        super().__init__("account", name, 0, until, until or now, now)
        self.fields["paused"] = True
        self.args = (f"Account {name} is paused. Ask the gateway operator to resume it.",)


class NobodyPays(AccountPaused):
    """A crash left no good word on who pays. The text has the cause and the command that repairs it."""

    def __init__(self, name=""):
        super().__init__(name, None, time.time())
        self.fields.update(payer="nobody")
        self.args = (nobody_pays,)


def require_payer():
    if nobody_pays:
        raise NobodyPays()


class NoCodexConsent(AccountPaused):
    """The consent to spend Codex credits names accounts, and this one came later."""

    def __init__(self, name, now):
        super().__init__(name, None, now)
        self.args = (
            f"Nobody allowed Codex credits for account {name}. Repeat `dot_bridge gateway configure` with "
            "--allow-codex-credits to allow them for all present members.",
        )


# One writer per gateway. The operator freezes its mapped page under the SQLite
# writer before installing a pause. Byte 0 stops new publications, byte 1 names
# the slot being read, byte 2 marks a writer. A crash leaves the last slot intact.
_SLOT = 65536


class _Activity:
    def __init__(self, path, file, zero_caps):
        self.zero_caps = zero_caps
        self.path = path
        size = 3 + 2 * _SLOT
        # A mapped write into an unallocated hole can terminate the gateway on a full disk.
        if hasattr(os, "posix_fallocate"):
            try:
                os.posix_fallocate(file.fileno(), 0, size)
            except OSError as exc:
                if exc.errno not in (errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL):
                    raise
                file.write(bytes(size))
        else:
            file.write(bytes(size))
        file.flush()
        self.page = mmap.mmap(file.fileno(), 0)
        self.runs = {}
        self.last = {}

    def publish(self, run, value=None, previous=None, finished=None):
        page = self.page
        page[2] = 1
        try:
            if page[0] or (previous and previous not in self.runs):
                return False
            if previous:
                name, _ = self.runs.pop(previous)
                if finished is not None:
                    self.last[name] = finished
            if value:
                self.runs[run] = value
            data = json.dumps((self.runs, self.last), separators=(",", ":")).encode()
            if len(data) + 4 > _SLOT:
                page[0] = 1
                return False
            slot = 1 - page[1]
            start = 3 + slot * _SLOT
            page[start : start + 4 + len(data)] = len(data).to_bytes(4) + data
            page[1] = slot
            return True
        finally:
            page[2] = 0

    @staticmethod
    def freeze(path, live):
        with path.open("r+b") as file, mmap.mmap(file.fileno(), 0) as page:
            page[0] = 1
            deadline = monotonic() + LOCK_S
            while page[2] and live():
                if monotonic() >= deadline:
                    raise BridgeError("A gateway is updating its running turns. Retry after it finishes.")
                time.sleep(0.001)
            start = 3 + page[1] * _SLOT
            size = int.from_bytes(page[start : start + 4])
            if not size:
                return {}, {}
            return json.loads(page[start + 4 : start + 4 + size])


class Shares:
    def __init__(self, home, *, serving=False):
        self._serving = serving
        self._activity_lock = threading.Lock()
        self._mapped = None
        self.home = home
        self._guard, self._writer = threading.Lock(), threading.Lock()
        self._lease = None  # The locked file that says to every other gateway: this process lives.
        self._over = {}  # Turns that ended while the file could not be written.
        self._placed = set()  # Turns that hold a place at a number that the operator set.

    @property
    def path(self):
        # Looked up when a limit is read or set. A gateway needs no home to start.
        return self.home / ".dot_bridge" / "gateway-shares.sqlite3"

    def exists(self):
        try:
            self.path.stat()
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError as exc:
            raise BridgeError(
                "Cannot inspect gateway conversation shares. Check access to the profile directory."
            ) from exc
        return True

    def _ensure_file(self):
        if not self.exists():
            make_directory(self.path.parent, parents=True, exist_ok=True)
            with suppress(FileExistsError):
                self.path.touch(mode=0o600, exist_ok=False)

    def _available(self):
        """False when this home has no limits and cannot store any. A turn needs no limit file."""
        try:
            self._ensure_file()
        except OSError:
            return False
        return True

    @contextmanager
    def transaction(self, *, preview=False, timeout=None):
        # SQLite serves its waiters in no order. The threads of one gateway queue here, so only one of them competes.
        timeout = LOCK_S if timeout is None else timeout
        if not self._writer.acquire(timeout=timeout):
            raise BridgeError(
                "Another request on this gateway holds the conversation share lock. Retry after it finishes."
            )
        try:
            if self._mapped is not None:
                # Registration already created the private database. Do not recreate
                # it with default permissions if it disappears during service.
                connection = sqlite3.connect(self.path.absolute().as_uri() + "?mode=rw", timeout=timeout, uri=True)
            else:
                if not preview:
                    self._ensure_file()
                path = ":memory:" if preview and not self.exists() else self.path
                connection = sqlite3.connect(path, timeout=timeout)
            with closing(connection) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("PRAGMA user_version").fetchone()[0] < 3:
                    self._initialize(db)
                now = time.time()
                db.execute("DELETE FROM codex_pauses WHERE until<=?", (now,))
                for (name,) in db.execute("SELECT name FROM pauses WHERE until<=?", (now,)).fetchall():
                    self._resume(db, name)
                yield db
                if preview:
                    db.rollback()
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

    @staticmethod
    def _initialize(db):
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
        db.execute(
            "CREATE TABLE IF NOT EXISTS pauses (name TEXT PRIMARY KEY, since REAL, until REAL, previous_max INTEGER, previous_until REAL)"
        )
        db.execute("CREATE TABLE IF NOT EXISTS account_runs (run TEXT PRIMARY KEY, name TEXT, kind TEXT, holder TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS account_last (name TEXT PRIMARY KEY, finished REAL)")
        db.execute("CREATE TABLE IF NOT EXISTS codex_pauses (name TEXT PRIMARY KEY, since REAL, until REAL)")
        # Supported older writers use INSERT OR REPLACE for set. An identical zero is still an operator edit.
        db.execute(
            "CREATE TRIGGER IF NOT EXISTS remember_zero_limit AFTER INSERT ON limits "
            "WHEN NEW.kind='account' AND NEW.maximum=0 BEGIN "
            "UPDATE pauses SET previous_max=0,previous_until=NEW.until WHERE name=NEW.name AND until IS NEW.until; END"
        )
        db.execute("CREATE TABLE IF NOT EXISTS activity_pages (holder TEXT PRIMARY KEY)")
        db.execute("PRAGMA user_version=3")

    @staticmethod
    def _places(db):
        """Older gateways of this home do not know these. They only keep an idle place longer."""
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='doubtful'").fetchone():
            return
        # A turn that runs at a place, and the gateway that serves it. `running` has the ones on Codex credits.
        db.execute(
            "CREATE TABLE IF NOT EXISTS places (run TEXT, kind TEXT, name TEXT, conversation TEXT, holder TEXT, "
            "PRIMARY KEY(run,kind,name))"
        )
        # A place whose turn provably ended. It counts only for the visit that it was written for.
        db.execute(
            "CREATE TABLE IF NOT EXISTS resting (kind TEXT, name TEXT, conversation TEXT, seen REAL, since REAL, "
            "PRIMARY KEY(kind,name,conversation))"
        )
        # A turn of this conversation was lost and can still run. The end of another turn says nothing about it.
        db.execute(
            "CREATE TABLE IF NOT EXISTS doubtful (kind TEXT, name TEXT, conversation TEXT, until REAL, "
            "PRIMARY KEY(kind,name,conversation))"
        )

    @staticmethod
    def _doubt(db, subject, conversation, now):
        db.execute("INSERT OR REPLACE INTO doubtful VALUES(?,?,?,?)", (*subject, conversation, now + RETURN))
        db.execute("DELETE FROM resting WHERE kind=? AND name=? AND conversation=?", (*subject, conversation))

    def start(self):
        # A busy writer must not hold up server startup. Admission will retry
        # registration under the normal timeout before sending any work.
        with suppress(BridgeError):
            with self.transaction(timeout=0) as db:
                self._open_page(db)

    def _publish(self, *args, **kwargs):
        with self._activity_lock:
            return self._mapped is not None and self._mapped.publish(*args, **kwargs)

    def _open_page(self, db):
        if (
            not self._serving
            or db.execute("SELECT 1 FROM pauses UNION ALL SELECT 1 FROM codex_pauses LIMIT 1").fetchone()
        ):
            return
        holder = self._holder()
        with self._activity_lock:
            if self._mapped is not None and not self._mapped.page[0]:
                return
            path = self.path.parent / (holder + ".activity")
            if self._mapped is not None:
                self._mapped.page.close()
                self._mapped = None
                path.unlink(missing_ok=True)
            zero_caps = db.execute("SELECT 1 FROM limits WHERE kind='account' AND maximum=0 LIMIT 1").fetchone()
            file = page = None
            try:
                with open(path, "x+b", opener=lambda p, flags: os.open(p, flags, 0o600)) as file:
                    page = _Activity(path, file, bool(zero_caps))
                db.execute("INSERT INTO activity_pages VALUES(?)", (holder,))
                # No other thread may publish until operators can see the registration.
                db.commit()
            except BaseException as exc:
                if page is not None:
                    page.page.close()
                if file is not None:  # Exclusive creation succeeded. Only this attempt owns the name.
                    with suppress(OSError):
                        path.unlink()
                if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
                    return  # Admission still records this turn in the database.
                raise
            self._mapped = page

    def _drain(self, db, only=None):
        for (holder,) in db.execute("SELECT holder FROM activity_pages").fetchall():
            if only and holder != only:
                continue
            if not re.fullmatch(r"gateway-run-[0-9a-f]{16}", holder):
                raise BridgeError("Invalid gateway activity record. Check the share database.")
            path = self.path.parent / (holder + ".activity")
            runs, last = _Activity.freeze(path, lambda: self._lives(holder))
            db.executemany(
                "INSERT OR REPLACE INTO account_runs VALUES(?,?,?,?)",
                ((key, name, kind, holder) for key, (name, kind) in runs.items()),
            )
            db.executemany(
                "INSERT INTO account_last VALUES(?,?) ON CONFLICT(name) DO UPDATE SET finished=max(finished,excluded.finished)",
                last.items(),
            )
            db.execute("DELETE FROM activity_pages WHERE holder=?", (holder,))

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
        self._serving = False
        if self._mapped is not None:
            imported = False
            try:
                with self.transaction() as db:
                    self._drain(db, self._lease[0])
                imported = True
            except BridgeError:
                log.warning("Gateway activity remains on disk. Check gateway share list.")
            finally:
                with self._activity_lock:
                    page, self._mapped = self._mapped, None
                    page.page.close()
                    if imported:
                        with suppress(OSError):
                            page.path.unlink(missing_ok=True)
        with self._guard:
            lease, self._lease = self._lease, None
        if lease:
            lease[1].release()
            with suppress(OSError):
                (self.path.parent / (lease[0] + ".lock")).unlink(missing_ok=True)

    def _refresh(self, db, now):
        """A place lasts as long as its turn runs, whatever the clock does. All other times count from now at the latest."""
        self._places(db)
        ended = self._over.copy()
        for run, (rest, idle) in ended.items():
            self._end(db, run, rest, now, idle)
        db.execute(
            "UPDATE visits SET seen=? WHERE kind=? AND name=? AND conversation IN (SELECT conversation FROM running)",
            (now, *CODEX),
        )
        for (holder,) in db.execute("SELECT DISTINCT holder FROM running").fetchall():
            if not self._lives(holder):
                # Nobody reads its turns now. Their clients have the usual time to come back.
                for (name,) in db.execute("SELECT conversation FROM running WHERE holder=?", (holder,)).fetchall():
                    self._doubt(db, CODEX, name, now)
                db.execute("DELETE FROM running WHERE holder=?", (holder,))
        for (holder,) in db.execute("SELECT DISTINCT holder FROM places").fetchall():
            if not self._lives(holder):
                for *subject, name in db.execute(
                    "SELECT kind,name,conversation FROM places WHERE holder=?", (holder,)
                ).fetchall():
                    self._doubt(db, subject, name, now)
                db.execute("DELETE FROM places WHERE holder=?", (holder,))
        db.execute("DELETE FROM doubtful WHERE until<=?", (now,))
        db.execute("UPDATE doubtful SET until=? WHERE until>?", (now + RETURN, now + RETURN))
        db.execute("UPDATE visits SET seen=? WHERE seen>?", (now, now))
        db.execute("UPDATE resting SET seen=min(seen,?),since=min(since,?) WHERE seen>? OR since>?", (now,) * 4)
        return ended

    @staticmethod
    def _rest(db, subject, conversation, now):
        """This turn provably ended. Beside a doubt the row only says that no new one came. `_idle` asks for both."""
        db.execute(
            "INSERT OR REPLACE INTO resting SELECT kind,name,conversation,seen,? FROM visits "
            "WHERE kind=? AND name=? AND conversation=?",
            (now, *subject, conversation),
        )

    @classmethod
    def _end(cls, db, run, rest, now, idle=False):
        account = db.execute("SELECT name FROM account_runs WHERE run=?", (run,)).fetchone()
        if account:
            if rest is None:
                # Reader detachment is not evidence that the service finished.
                db.execute("UPDATE account_runs SET holder=NULL WHERE run=?", (run,))
                return
            db.execute("DELETE FROM account_runs WHERE run=?", (run,))
            db.execute("INSERT OR REPLACE INTO account_last VALUES(?,?)", (*account, now))
            return
        for *subject, conversation in db.execute(
            "SELECT kind,name,conversation FROM places WHERE run=?", (run,)
        ).fetchall():
            db.execute("DELETE FROM places WHERE run=? AND kind=? AND name=?", (run, *subject))
            others = db.execute(
                "SELECT 1 FROM places WHERE kind=? AND name=? AND conversation=?", (*subject, conversation)
            ).fetchone()
            if not idle:
                cls._doubt(db, subject, conversation, now)
            elif not others:
                cls._rest(db, subject, conversation, now)
        row = db.execute("SELECT conversation FROM running WHERE run=?", (run,)).fetchone()
        if not row:
            return
        db.execute("DELETE FROM running WHERE run=?", (run,))
        if not idle:
            cls._doubt(db, CODEX, *row, now)
        if not db.execute("SELECT 1 FROM running WHERE conversation=?", row).fetchone():
            doubt = db.execute(
                "SELECT 1 FROM doubtful WHERE kind=? AND name=? AND conversation=? AND until>?", (*CODEX, *row, now)
            ).fetchone()
            seen = now - RETURN + REST if rest and not doubt else now
            db.execute("UPDATE visits SET seen=? WHERE kind=? AND name=? AND conversation=?", (seen, *CODEX, *row))
            if idle:
                cls._rest(db, CODEX, *row, now)

    def end_place(self, run, rest, idle):
        """The turn at a place is over. `idle`: this is proven, so whoever needs the place takes it at once."""
        if run in self._placed:
            self._placed.discard(run)
            self.end(run, rest, idle)

    def end(self, run, rest, idle=False):
        """This turn is over. `rest`: it has answered, so its place is free a minute later without a next message."""
        if rest is not None and self._mapped and self._publish(None, previous=run, finished=time.time()):
            return
        self._over[run] = rest, idle
        try:
            with self.transaction() as db:
                self._places(db)
                if self._mapped and (rest is None or self._mapped.page[0]):
                    self._drain(db, self._lease[0])
                self._end(db, run, rest, time.time(), idle)
                # Take and release the process lease under the same writer as the rows it protects.
                if self._lease and not self._serving and self._mapped is None:
                    holder = self._lease[0]
                    if not db.execute(
                        "SELECT 1 FROM account_runs WHERE holder=? UNION ALL SELECT 1 FROM running WHERE holder=? "
                        "UNION ALL SELECT 1 FROM places WHERE holder=? LIMIT 1",
                        (holder, holder, holder),
                    ).fetchone():
                        self.close()
        except BridgeError:
            log.warning("the end of a turn is not written yet; the next request writes it")
            return
        self._over.pop(run, None)

    @staticmethod
    def _last_warning(db, name, credits, pools):
        selected = ("dot", "codex") if credits == "both" else (credits,)
        affected = []
        for credit in selected:
            table = "codex_pauses" if credit == "codex" else "pauses"
            closed = {row[0] for row in db.execute(f"SELECT name FROM {table}")}
            if credit == "dot":
                closed.update(
                    row[0]
                    for row in db.execute(
                        "SELECT name FROM limits WHERE kind='account' AND maximum=0 AND (until IS NULL OR until>?)",
                        (time.time(),),
                    )
                )
            if any(name in pool and not (pool - closed - {name}) for pool in pools):
                affected.append(credit)
        if affected:
            return f"This pauses the last account for {' and '.join(affected)} credits in a pool. New conversations on those credits will stop."

    def pause(self, name, until, credits="both", *, pools=(), allow_last=False, preview=False):
        with self.transaction(preview=preview) as db:
            now = time.time()
            if until is not None and until <= now:
                raise ValidationError("Use a future ISO 8601 time with a UTC offset for --until.")
            warning = self._last_warning(db, name, credits, pools) if pools else None
            if preview:
                return warning
            if warning and not allow_last:
                raise ValidationError(warning + " Use --allow-last to confirm.")
            self._drain(db)
            if credits in ("both", "codex"):
                db.execute(
                    "INSERT INTO codex_pauses VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET until=excluded.until",
                    (name, now, until),
                )
            if credits == "codex":
                return warning
            # Keep an ordinary zero limit for earlier gateways. A repeated pause keeps the original limit.
            previous = db.execute(
                "SELECT maximum,until FROM limits WHERE kind='account' AND name=?", (name,)
            ).fetchone()
            saved = db.execute("SELECT until,previous_max,previous_until FROM pauses WHERE name=?", (name,)).fetchone()
            if saved and previous == (0, saved[0]):
                previous = (saved[1], saved[2]) if saved[1] is not None else None
            # An older gateway cannot restore a cap when a temporary zero expires.
            # Keep any cap that must still apply after expiry, even if every updated gateway has stopped.
            keep_cap = until is not None and previous and (previous[1] is None or previous[1] > until)
            legacy = previous if keep_cap else (0, until)
            db.execute("INSERT OR REPLACE INTO limits VALUES('account',?,?,?)", (name, *legacy))
            # Save the intended restoration after installing our own zero, in the same transaction.
            db.execute(
                "INSERT INTO pauses VALUES(?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
                "until=excluded.until,previous_max=excluded.previous_max,previous_until=excluded.previous_until",
                (name, now, until, *(previous or (None, None))),
            )
            return warning

    @staticmethod
    def _resume(db, name):
        row = db.execute("SELECT previous_max,previous_until,until FROM pauses WHERE name=?", (name,)).fetchone()
        if row:
            db.execute("DELETE FROM pauses WHERE name=?", (name,))
            removed = db.execute(
                "DELETE FROM limits WHERE kind='account' AND name=? AND maximum=0 AND until IS ?", (name, row[2])
            )
            if removed.rowcount and row[0] is not None:
                db.execute("INSERT INTO limits VALUES('account',?,?,?)", (name, row[0], row[1]))

        return bool(row)

    def resume(self, name, credits="both"):
        with self.transaction() as db:
            resumed = False
            if credits in ("both", "codex"):
                resumed = bool(db.execute("DELETE FROM codex_pauses WHERE name=?", (name,)).rowcount)
            if credits in ("both", "dot"):
                resumed = self._resume(db, name) or resumed
        return resumed

    @staticmethod
    def _paused(db, name, credits="dot"):
        table = "codex_pauses" if credits == "codex" else "pauses"
        row = db.execute(f"SELECT until FROM {table} WHERE name=?", (name,)).fetchone()
        if row:
            return AccountPaused(name, row[0], time.time())

    def _open_accounts(self, *, check_caps=False):
        # A pause or a new zero cap freezes the page before the change commits.
        with self._activity_lock:
            page = self._mapped
            return page is not None and not page.page[0] and not (check_caps and page.zero_caps)

    def paused(self, name, credits="dot"):
        if nobody_pays:
            return NobodyPays(name)
        if self._open_accounts():
            return None
        if self.exists():
            with self.transaction() as db:
                if credits == "both":
                    dot = self._paused(db, name)
                    if dot and (codex := self._paused(db, name, "codex")):
                        return min((dot, codex), key=ShareLimit.next_opening)
                    return None
                return self._paused(db, name, credits)

    def require_usage_read(self, name):
        """Account-wide service readings use the identity shared by both credit types."""
        if not self._open_accounts() and self.exists():
            with self.transaction() as db:
                for credit in ("dot", "codex"):
                    if refusal := self._paused(db, name, credit):
                        raise refusal

    def all_paused_indefinitely(self, profiles):
        from .profiles import signed_out

        if nobody_pays:
            return True
        if not profiles or not self.exists():
            return False
        with self.transaction() as db:
            closed = {
                (name, credit)
                for credit, table in (("codex", "codex_pauses"), ("dot", "pauses"))
                for (name,) in db.execute(f"SELECT name FROM {table} WHERE until IS NULL")
            }
        return any((ctx.name, credit) in closed for ctx, credit in profiles) and all(
            (ctx.name, credit) in closed or signed_out(ctx.codex_home) for ctx, credit in profiles
        )

    @contextmanager
    def use(self, name, kind):
        """Serialize admission with pause. A detached worker holds its claim through the last tool result."""
        require_payer()
        from .replay import current_receipt

        receipt = current_receipt.get()
        run = secrets.token_hex(16)
        if receipt:
            # Recovery must identify the claim even if this process never gets the submission reply.
            run = self._pending(name, receipt) + "." + run
        if not self._publish(run, (name, kind)):
            if not self._available():
                yield lambda handle: None
                return
            with self.transaction() as db:
                if error := self._paused(db, name, kind):
                    raise error
                holder = self._holder()
                db.execute("INSERT INTO account_runs VALUES(?,?,?,?)", (run, name, kind, holder))
                if (
                    self._mapped
                    and self._mapped.page[0]
                    and db.execute("SELECT 1 FROM activity_pages WHERE holder=?", (holder,)).fetchone()
                ):
                    # Keep the frozen file intact until its import commits.
                    self._drain(db, holder)
                else:
                    self._open_page(db)
        attached = False

        def attach(handle):
            nonlocal attached
            self.track(name, kind, handle, run)
            attached = True

        try:
            yield attach
        except (BridgeError, OSError) as exc:
            from .asb import rejected_before_commit

            if (
                not attached
                and receipt
                and receipt.data.get("phase") in ("dispatching", "admitted")
                and not getattr(exc, "before_dispatch", False)
                and not rejected_before_commit(exc)
            ):
                # A lost acknowledgement does not end the turn. Its receipt can reconcile it later.
                attached = True
                try:
                    with self.transaction() as db:
                        self._drain(db)
                        db.execute("UPDATE account_runs SET holder=NULL WHERE run=?", (run,))
                except BridgeError:
                    log.warning("Could not mark a gateway submission unconfirmed. Check gateway share list.")
            raise
        finally:
            if not attached:
                self.end(run, False)

    @staticmethod
    def _pending(name, receipt):
        return hashlib.sha256(repr(("pending", name, receipt.path.stem)).encode()).hexdigest()

    @staticmethod
    def _forget_readers(db, identity):
        # Include the unsuffixed registration written by earlier gateways.
        db.execute("DELETE FROM account_runs WHERE run=? OR run GLOB ?", (identity, identity + ".*"))

    def recover(self, name, handle, receipt):
        reservation = self._pending(name, receipt) if receipt else None
        if handle is None:
            if reservation:
                with self.transaction() as db:
                    self._drain(db)
                    self._forget_readers(db, reservation)
        else:
            self.track(name, "recovered", handle, reservation)

    def track(self, name, kind, handle, reservation=None):
        """Transfer a claim to a reader of the same turn without persisting service identifiers."""
        run = reservation
        if handle.turn_id:
            identity = hashlib.sha256(repr((name, handle.session.thread_id, handle.turn_id)).encode()).hexdigest()
            reader = identity + "." + secrets.token_hex(16)
            try:
                if not (reservation and self._publish(reader, (name, kind), previous=reservation)):
                    with self.transaction() as db:
                        if kind == "recovered" or not reservation or (self._mapped and self._mapped.page[0]):
                            self._drain(db)
                        # Replace the prior reader atomically, including the original unsuffixed format.
                        # A late callback names only its own registration.
                        self._forget_readers(db, identity)
                        db.execute("INSERT INTO account_runs VALUES(?,?,?,?)", (reader, name, kind, self._holder()))
                        if reservation:
                            self._forget_readers(db, reservation)
                run = reader
            except BridgeError:
                # The submission already happened. Retain the original reservation.
                log.warning("Could not update the gateway turn reader. Check gateway share list.")
        if run:

            def finish():
                detached = handle.error_code == "stream_lost" and not handle.closed_by_service
                self.end(run, None if detached else False)

            handle.when_over(finish)

    def call(self, profile, kind, function, /, *args, **kwargs):
        """Claim the credits for each synchronous turn when it starts."""
        from functools import partial

        if "default_plane" in kwargs:
            # A wholly paused batch can be refused before queuing. Each task also checks at dispatch.
            planes = {item.get("plane") or kwargs["default_plane"] for item in args[0] if isinstance(item, dict)}
            if len(planes) == 1:
                credits = "codex" if "subagent" in planes else kind
                if refusal := self.paused(profile, credits):
                    raise refusal
            return function(*args, gateway_run=partial(self.call, profile, kind), **kwargs)
        subagent = kwargs.get("plane", kwargs.get("mode")) == "subagent"
        if subagent and kwargs.get("fallback_plane") == "room":
            kwargs["room_fallback"] = partial(self.call, profile, kind)
        with self.use(profile, "codex" if subagent else kind):
            return function(*args, **kwargs)

    def set(self, kind, name, maximum, until):
        if type(maximum) is not int or not 0 <= maximum < 2**63:
            raise ValidationError("Use a nonnegative whole number for --max.")
        with self.transaction() as db:
            if kind == "account" and self._paused(db, name):
                raise ValidationError("Account is paused. Resume it before changing its limit.")
            if kind == "account" and maximum == 0:
                self._drain(db)
            db.execute("INSERT OR REPLACE INTO limits VALUES(?,?,?,?)", (kind, name, maximum, until))

    def remove(self, kind, name):
        with self.transaction() as db:
            if kind == "account" and self._paused(db, name):
                raise ValidationError("Account is paused. Resume it before removing its limit.")
            db.execute("DELETE FROM limits WHERE kind=? AND name=?", (kind, name))

    def _activity(self, db, name, since, credits):
        running = {}
        unknown = 0
        for kind, holder, count in db.execute(
            "SELECT kind,holder,count(*) FROM account_runs WHERE name=? GROUP BY kind,holder", (name,)
        ):
            if holder and self._lives(holder):
                running[kind] = running.get(kind, 0) + count
            else:
                # Losing a gateway says nothing about the end of a remote turn.
                unknown += count
        last = db.execute("SELECT finished FROM account_last WHERE name=?", (name,)).fetchone()
        finished = timestamp(last[0]) if last else None
        work = ", ".join(f"{count} {kind}" for kind, count in sorted(running.items())) or "none"
        if unknown:
            work += f", {unknown} unconfirmed after reader loss"
        label = {"both": "Dot and Codex", "dot": "Dot", "codex": "Codex"}[credits]
        return dict(
            credits=credits,
            paused=True,
            since=timestamp(since),
            running=running,
            unconfirmed=unknown,
            last_use_at=finished,
            summary=f"{name} paused for {label} credits since {timestamp(since)}. Running: {work}. Last observed end: {finished or 'unknown'}.",
        )

    def list(self):
        with self.transaction() as db:
            # An older writer can remove the compatibility limit. Always show the actual pause.
            pauses = dict(db.execute("SELECT name,since FROM pauses"))
            codex = {
                name: (since, end)
                for name, since, end in db.execute("SELECT name,since,until FROM codex_pauses ORDER BY name")
            }
            rows = db.execute(
                "SELECT * FROM limits WHERE (until IS NULL OR until>?) AND (kind!='account' OR name NOT IN (SELECT name FROM pauses)) "
                "UNION ALL SELECT 'account',name,0,until FROM pauses ORDER BY kind,name",
                (time.time(),),
            )
            result = []
            for kind, name, n, end in rows:
                item = {kind: name, "max": n, "until": timestamp(end) if end else None}
                if kind == "account" and name in pauses:
                    credits = "dot"
                    if codex.get(name) == (pauses[name], end):
                        credits = "both"
                        del codex[name]
                    item.update(self._activity(db, name, pauses[name], credits))
                result.append(item)
            for name, (since, end) in codex.items():
                result.append(
                    dict(
                        account=name,
                        max=0,
                        until=timestamp(end) if end else None,
                        **self._activity(db, name, since, "codex"),
                    )
                )
            return result

    def fallback_usage(self, limit, *, reason=None, give_back=None):
        """Today's messages of pool requests that Codex credits answer. `reason` takes one. `give_back`: the day of one
        that the service provably refused. `limit` None: the user set none. All gateways of this home share them."""
        with self.transaction(preview=reason is None and give_back is None) as db:
            now = time.time()
            day = int(now // 86400)
            db.execute(
                "CREATE TABLE IF NOT EXISTS fallback(day INTEGER PRIMARY KEY, used INTEGER, since REAL, reason TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS fallback_why(day INTEGER, reason TEXT, used INTEGER, UNIQUE(day,reason))"
            )
            if give_back is not None:
                db.execute("UPDATE fallback SET used=used-1 WHERE day=? AND used>0", give_back[:1])
                db.execute("UPDATE fallback_why SET used=used-1 WHERE day=? AND reason=? AND used>0", give_back)
            row = db.execute("SELECT used,since,reason FROM fallback WHERE day=?", (day,)).fetchone()
            used, since, why = row or (0, None, None)
            reserved = bool(reason and (limit is None or used < limit))
            if reserved:
                used += 1
                if not since or reason not in ("continuation", why):
                    since, why = now, reason
                # Not only yesterday: a clock that jumps ahead and back must not begin the count of today again.
                db.execute("DELETE FROM fallback WHERE day<?", (day - 400,))
                db.execute("DELETE FROM fallback_why WHERE day<?", (day - 400,))
                db.execute("INSERT OR REPLACE INTO fallback VALUES (?,?,?,?)", (day, used, since, why))
                db.execute("INSERT OR IGNORE INTO fallback_why VALUES (?,?,0)", (day, reason))
                db.execute("UPDATE fallback_why SET used=used+1 WHERE day=? AND reason=?", (day, reason))
            return dict(
                day=day,
                limit=limit,
                used=used,
                left=None if limit is None else max(0, limit - used),
                since=timestamp(since) if since else None,
                reason=why,
                reasons=dict(db.execute("SELECT reason,used FROM fallback_why WHERE day=? AND used>0", (day,))),
                reset=timestamp((day + 1) * 86400),
                **({"reserved": reserved} if reason else {}),
            )

    def places(self):
        """The same numbers without their times, for who only counts. It reads and never waits for a writer."""
        if not self.exists():
            return {}
        try:
            with closing(sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro", timeout=0.2, uri=True)) as db:
                rows = db.execute("SELECT kind,name,maximum,until FROM limits").fetchall()
        except sqlite3.Error as exc:
            raise BridgeError("Cannot read gateway conversation shares.") from exc
        now = time.time()
        return {(kind, name): maximum for kind, name, maximum, until in rows if until is None or until > now}

    def policies(self):
        """The active configured maxima. Visits and queue heartbeats do not change these."""
        with self.transaction() as db:
            return {
                (kind, name): (maximum, timestamp(end) if end else None)
                for kind, name, maximum, end in db.execute(
                    "SELECT * FROM limits WHERE until IS NULL OR until>?", (time.time(),)
                )
            }

    def closed(self, kind, name):
        """The refusal of a place count of zero, None if this one takes new conversations. A read only."""
        if nobody_pays:
            return NobodyPays(name)
        if kind == "account" and self._open_accounts(check_caps=True):
            return None
        if not self.exists():
            return None
        with self.transaction() as db:
            if kind == "account" and (error := self._paused(db, name)):
                return error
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

    def admit(self, subjects, conversation, *, run=None, now=None, require_open_account=False, account=None):
        """`run`: the turn that takes the places. It holds them until `end_place`."""
        try:
            self.admit_many(
                subjects, [conversation], run=run, now=now, require_open_account=require_open_account, account=account
            )
        except ShareLimit as exc:
            exc.conversation = conversation
            raise

    def admit_many(self, subjects, conversations, *, run=None, now=None, require_open_account=False, account=None):
        require_payer()
        # Admission checks pauses before taking places. An iterator must supply the same subjects to both.
        subjects = tuple(subjects)
        if not self._available() and CODEX not in subjects:
            return
        refusal = None
        with self.transaction() as db:
            now = time.time() if now is None else now
            ended = self._refresh(db, now)
            # A refusal takes back every place of this batch. What `_refresh` found out stays: else each refused try
            # would renew the place of a dead gateway, or of a clock that went back.
            db.execute("SAVEPOINT places")
            try:
                names = {name for kind, name in subjects if kind == "account"}
                if account:
                    names.add(account)
                for name in names:
                    if error := self._paused(db, name, "codex" if CODEX in subjects else "dot"):
                        raise error
                self._take(db, subjects, conversations, now, require_open_account)
                if run:
                    [conversation] = conversations
                    if CODEX in subjects:
                        db.execute("INSERT OR REPLACE INTO running VALUES(?,?,?)", (run, conversation, self._holder()))
                        self._placed.add(run)
                    for kind, name in self._limited(db, subjects, now):
                        db.execute(
                            "INSERT OR REPLACE INTO places VALUES(?,?,?,?,?)",
                            (run, kind, name, conversation, self._holder()),
                        )
                        self._placed.add(run)
            except ShareLimit as exc:
                db.execute("ROLLBACK TO places")
                refusal = exc
        # Forget deferred ends only after the transaction has committed.
        for finished in ended:
            self._over.pop(finished, None)
        if refusal:
            raise refusal

    @staticmethod
    def _limited(db, subjects, now):
        """The subjects beside the Codex credits that have a number of places."""
        return [
            subject
            for subject in subjects
            if tuple(subject) != CODEX
            and db.execute(
                "SELECT 1 FROM limits WHERE kind=? AND name=? AND maximum>0 AND (until IS NULL OR until>?)",
                (*subject, now),
            ).fetchone()
        ]

    @staticmethod
    def _idle(db, subject, since):
        """The conversations that hold a place there without a turn, the longest idle first."""
        rows = db.execute(
            "SELECT v.conversation FROM visits v JOIN resting r USING(kind,name,conversation) "
            "WHERE v.kind=? AND v.name=? AND v.seen>? AND v.seen=r.seen "
            "AND NOT EXISTS(SELECT 1 FROM places p WHERE p.kind=v.kind AND p.name=v.name AND p.conversation=v.conversation) "
            "AND NOT (v.kind=? AND v.name=? AND EXISTS(SELECT 1 FROM running u WHERE u.conversation=v.conversation)) "
            "AND NOT EXISTS(SELECT 1 FROM doubtful d WHERE d.kind=v.kind AND d.name=v.name "
            "AND d.conversation=v.conversation) "
            "ORDER BY r.since,v.conversation",
            (*subject, since, *CODEX),
        )
        return [name for (name,) in rows]

    @staticmethod
    def _unproven(db, subject, conversation):
        """It holds a place, no gateway runs a turn of it, and nothing proves that the last one ended."""
        key = (*subject, conversation)
        seen = db.execute("SELECT seen FROM visits WHERE kind=? AND name=? AND conversation=?", key).fetchone()
        if not seen:
            return False
        at_work = db.execute("SELECT 1 FROM places WHERE kind=? AND name=? AND conversation=?", key).fetchone() or (
            tuple(subject) == CODEX
            and db.execute("SELECT 1 FROM running WHERE conversation=?", (conversation,)).fetchone()
        )
        rests = db.execute(
            "SELECT 1 FROM resting WHERE kind=? AND name=? AND conversation=? AND seen=?", (*key, *seen)
        ).fetchone()
        return not at_work and not rests

    def _take(self, db, subjects, conversations, now, require_open_account):
        db.execute("DELETE FROM visits WHERE seen<=?", (now - RETURN,))
        db.execute(
            "DELETE FROM resting WHERE NOT EXISTS(SELECT 1 FROM visits v WHERE v.kind=resting.kind "
            "AND v.name=resting.name AND v.conversation=resting.conversation)"
        )
        conversations = tuple(dict.fromkeys(conversations))
        for subject in subjects:
            # Every return in this batch takes its place before we count room for new visits.
            new = []
            for conversation in conversations:
                if self._unproven(db, subject, conversation):
                    self._doubt(db, subject, conversation, now)  # Its last turn was lost, or an older gateway ran it.
                db.execute("DELETE FROM resting WHERE kind=? AND name=? AND conversation=?", (*subject, conversation))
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
                    # A conversation keeps its place between two messages only as long as nobody else needs it.
                    idle = self._idle(db, subject, now - held) if len(active) >= maximum > 0 else []
                    working = len(active) - len(idle)
                    # A free place belongs to those who have waited longer, also in another process.
                    ahead = self._ahead(db, subject, conversation) if working < maximum else 0
                    if maximum == 0 or working + ahead >= maximum:
                        if maximum == 0 or len(conversations) > maximum:
                            retry = until or now
                        elif working >= maximum:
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
                    for name in idle[: max(0, len(active) - maximum + 1)]:
                        db.execute("DELETE FROM visits WHERE kind=? AND name=? AND conversation=?", (*subject, name))
                db.execute("INSERT OR REPLACE INTO visits VALUES(?,?,?,?)", (*subject, conversation, now))
                db.execute("DELETE FROM queue WHERE kind=? AND name=? AND conversation=?", (*subject, conversation))
        # Admission succeeded for every subject. Release reservations at alternative accounts too.
        db.executemany("DELETE FROM queue WHERE conversation=?", ((c,) for c in conversations))


def pause_report(home):
    shares = Shares(home)
    if shares.exists():
        rows = [row for row in shares.list() if row.get("paused")]
        if rows:
            return {"gateway_pauses": rows}
    return {}


def member_pools(profile, account):
    """Use the saved pool and local sign-in state without contacting a gateway."""
    from .profiles import _index_profiles, _labels, _pool_entries, signed_out

    index = _index_profiles(profile.discovered)
    groups = []
    for entry in _pool_entries(profile.codex_home / ".dot_bridge" / "dot-pools.json", creating=True):
        if not isinstance(entry, dict):
            raise ValidationError("Expected a saved gateway pool.")
        group = {
            member.name if (member := index.get(label.casefold())) else label for label in _labels(entry.get("members"))
        }
        if account in group:
            groups.append(
                {
                    name
                    for name in group
                    if name == account or ((member := index.get(name.casefold())) and not signed_out(member.codex_home))
                }
            )
    if not groups and account == profile.name:
        groups.append({account})
    return groups


def command(home, args):
    op = args.registration
    if op == "grant":
        from .http_server import load_token_file

        if not args.token_file or args.maximum is not None or args.until is not None:
            raise ValidationError("Use gateway share grant --token-file FILE.")
        ids = [principal.principal_id for path in args.token_file for principal in load_token_file(path)]
        if not ids:
            raise ValidationError("No principals found. Supply a populated token file.")
        return {"principals": ids}
    shares = Shares(home)
    warning = None
    if op not in ("list", "set", "remove", "pause", "resume"):
        raise ValidationError("Choose gateway share set, list, remove, pause, resume or grant.")
    if op == "list":
        if args.codex or any(x is not None for x in (args.client, args.account, args.maximum, args.until)):
            raise ValidationError("gateway share list takes no share options.")
    else:
        kind, name = ("account", args.account) if args.account is not None else ("client", args.client)
        if args.codex:
            kind, name = CODEX
        if not valid_name(name):
            raise ValidationError("Select a token or pool member with --client NAME or --account NAME, or --codex.")
        if op in ("pause", "resume"):
            if kind != "account" or args.maximum is not None or (op == "resume" and args.until is not None):
                raise ValidationError("Use gateway share pause --account NAME [--until TIME] or resume --account NAME.")
            credits = getattr(args, "credits", None) or "both"
            until = expiry(args.until)
            preview = getattr(args, "dry_run", False)
            if op == "pause":
                pools = getattr(args, "member_pools", ())
                warning = shares.pause(
                    name, until, credits, pools=pools, allow_last=getattr(args, "allow_last", False), preview=preview
                )
                if not pools:
                    warning = "No saved pool lists this account. If it is the last serving account, new conversations on these credits will stop."
            elif not preview:
                changed = shares.resume(name, credits)
            if preview:
                plan = dict(
                    dry_run=True, operation=op, account=name, credits=credits, until=timestamp(until) if until else None
                )
                if warning:
                    plan["warning"] = warning
                return plan
        elif op == "set":
            shares.set(kind, name, args.maximum, expiry(args.until))
        else:
            if args.maximum is not None or args.until is not None:
                raise ValidationError("--max and --until require gateway share set.")
            shares.remove(kind, name)
    result = {"warning": warning} if warning else {}
    if op == "resume":  # Scripts call it to be sure, so an account without a pause is no failure.
        result["changed"] = changed
        if not changed:
            result["message"] = (
                f"Account {name!r} had no matching pause. dot_bridge gateway share list shows the pauses."
            )
    result["shares"] = shares.list() if op != "list" or shares.exists() else []
    if op == "pause":
        result["message"] = (
            "This pause covers updated gateways sharing this gateway profile. Older gateways can still serve work. "
            "Check direct users separately, including an MCP connection using the account home and apps signed in with the account."
        )
    if op == "set" and args.codex and args.maximum == 0:
        result["message"] = (
            "New Codex conversations are closed while this limit is zero. Running turns can finish. "
            "An existing conversation can continue while it holds a place."
        )
    return result
