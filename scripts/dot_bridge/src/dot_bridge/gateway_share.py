# SPDX-License-Identifier: 0BSD
"""Profile-local conversation limits shared by the command and serving processes."""

import math
import re
import sqlite3
import time
from time import monotonic
from contextlib import closing, contextmanager
from datetime import datetime, timezone

from .errors import BridgeError, ValidationError

ACTIVE = 180
RETURN = 900
REST = 60
# A request that waits for a place gives a sign of life this often. Without one it holds nobody up any more.
BEAT = 3
SILENT = 10
CODEX = ("codex", "all")  # The conversations on Codex credits, over all accounts of a pool.


def timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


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

    def __init__(self, kind, name, maximum, until, retry_at, now):
        self.kind = kind
        self.retry_after = max(1, math.ceil(retry_at - now))
        self.fields = {
            kind: name,
            "max": maximum,
            "until": timestamp(until) if until else None,
            "retry_at": timestamp(now + self.retry_after),
        }
        whose = "Codex credits have" if kind == "codex" else f"{kind.capitalize()} {name} has"
        super().__init__(
            f"{whose} a limit of {maximum} conversations "
            f"until {self.fields['until'] or 'changed'}. Retry at {self.fields['retry_at']}."
        )

    def next_opening(self):
        """Seconds before a place may open. An indefinite closure only has a suggested recheck time."""
        return self.retry_after if self.fields["max"] or self.fields["until"] else math.inf


class Shares:
    def __init__(self, home):
        self.home = home

    @property
    def path(self):
        # Looked up when a limit is read or set. A gateway needs no home to start.
        return self.home / ".dot_bridge" / "gateway-shares.sqlite3"

    def _available(self):
        """False when this home has no limits and cannot store any. A turn needs no limit file."""
        if not self.path.exists():
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.touch(mode=0o600)
            except OSError:
                return False
        return True

    @contextmanager
    def transaction(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path)) as db, db:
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
                yield db
        except (OSError, sqlite3.Error) as exc:
            raise BridgeError("Cannot read or update gateway conversation shares.") from exc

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
        """This conversation waits for a place at one of these. Repeat it as a sign of life."""
        now = monotonic()
        with self.transaction() as db:
            db.execute(
                "DELETE FROM queue WHERE conversation=? OR beat<? OR beat>?", (conversation, now - SILENT, now + 1)
            )
            for subject in subjects:
                db.execute("INSERT OR REPLACE INTO queue VALUES(?,?,?,?,?)", (*subject, conversation, since, now))

    def stop_waiting(self, conversation):
        with self.transaction() as db:
            db.execute("DELETE FROM queue WHERE conversation=?", (conversation,))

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

    def rest(self, subject, conversation):
        """Its turn ended and no command of it runs. Give its place away after a minute without a next message."""
        with self.transaction() as db:
            db.execute(
                "UPDATE visits SET seen=min(seen,?) WHERE kind=? AND name=? AND conversation=?",
                (time.time() - RETURN + REST, *subject, conversation),
            )

    def admit(self, subjects, conversation, *, now=None):
        self.admit_many(subjects, [conversation], now=now)

    def admit_many(self, subjects, conversations, *, now=None):
        if not self._available() and CODEX not in subjects:
            return
        with self.transaction() as db:
            now = time.time() if now is None else now
            db.execute("DELETE FROM visits WHERE seen<=?", (now - RETURN,))
            for conversation in conversations:
                for subject in subjects:
                    row = db.execute(
                        "SELECT maximum,until FROM limits WHERE kind=? AND name=? AND (until IS NULL OR until>?)",
                        (*subject, now),
                    ).fetchone()
                    if tuple(subject) == CODEX and not row:
                        row = (0, None)  # Closed until the operator names a number.
                    # A long command must not make room for one more here. The number protects small windows.
                    held = RETURN if tuple(subject) == CODEX else ACTIVE
                    if (
                        row
                        and not db.execute(
                            "SELECT 1 FROM visits WHERE kind=? AND name=? AND conversation=?", (*subject, conversation)
                        ).fetchone()
                    ):
                        maximum, until = row
                        active = db.execute(
                            "SELECT seen FROM visits WHERE kind=? AND name=? AND seen>? ORDER BY seen DESC",
                            (*subject, now - held),
                        ).fetchall()
                        # A free place belongs to those who have waited longer, also in another process.
                        ahead = self._ahead(db, subject, conversation) if len(active) < maximum else 0
                        if maximum == 0 or len(active) + ahead >= maximum:
                            if len(active) >= maximum:
                                retry = active[maximum - 1][0] + held if maximum else (until or now + 60)
                            else:
                                retry = now + SILENT
                            if capped:
                                # A place can be free long before its last possible moment. Clients wait as told.
                                retry = min(retry, now + REST)
                            raise ShareLimit(*subject, maximum, until, min(retry, until) if until else retry, now)
                    db.execute("INSERT OR REPLACE INTO visits VALUES(?,?,?,?)", (*subject, conversation, now))
                    db.execute("DELETE FROM queue WHERE conversation=?", (conversation,))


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
