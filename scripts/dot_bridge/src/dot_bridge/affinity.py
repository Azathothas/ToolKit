# SPDX-License-Identifier: 0BSD
"""Private Dot pool routing metadata. Never store a transcript, credential or worker id."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

from filelock import Timeout

from .profile_paths import make_directory
from . import replay
from .errors import BridgeError


log = logging.getLogger(__name__)


class _HealthWriteFailed(Exception):
    pass


class PoolError(BridgeError):
    def __init__(
        self, code: str = "pool_unavailable", *, retry_after: float = 1, status_code: int = 503, message: str = ""
    ):
        message = (
            message
            or {
                "pool_limited": "Dot pool members have reached their usage limit.",
                "pool_unavailable": "No compatible Dot worker is available. Retry shortly.",
                "pool_replay_required": "Resend complete client history and portable media without previous_response_id.",
                "pool_uncertain": "Submission unresolved. Retry the same request to reattach on its original member. "
                f"After {replay.MAX_OUTAGE_S // 60} minutes without evidence the gateway starts anew from the history.",
            }[code]
        )
        super().__init__(message, code=code)
        self.status_code = status_code
        self.retry_after = max(1, math.ceil(retry_after))


def digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Intent:
    account: str
    binding: str
    fingerprint: str
    receipt_key: str
    fresh: bool
    failover: bool
    keyed: bool = False
    resume_only: bool = False
    # The request replaces a lost turn. Its history is all that is left, so nobody may trim it, also on a repeat.
    anew: bool = False
    substitute: str = ""
    effort: str = ""
    codex: bool = False  # A Dot pool went on with Codex credits.
    attempt: str = ""  # The line of this submission among those that may have run the message.


@dataclass(frozen=True)
class Route:
    revision: str
    account: str = ""
    binding: str = ""
    environment: str = "none"
    pending: tuple[str, ...] = ()
    intent: Intent | None = None
    replayable: bool = False
    # A previous, proven refusal can survive a retry with the required full transcript.
    refused: bool = False
    # When a request first found that nobody can say how the turn of `intent` stands.
    open_since: float = 0
    open_clock: dict | None = None
    substituted_for: str = ""
    attempt: str = ""  # The submission whose turn waits for the results of its calls.
    codex_at: float = 0  # Last use of Codex credits by a conversation of a Dot pool. 0: it is on Dot.
    placed_at: float = 0  # Last successful finish of a conversation placed from an all-account wait.


# 0.1.17 cannot read a row with a field that it does not know. Such a field is stored only when it says something.
_LATER_FIELDS = {
    "codex",
    "codex_at",
    "attempt",
    "anew",
    "open_since",
    "open_clock",
    "substitute",
    "effort",
    "substituted_for",
    "placed_at",
}


def _dump(record: Intent | Route | Health) -> str:
    return json.dumps(asdict(record, dict_factory=lambda row: {k: v for k, v in row if v or k not in _LATER_FIELDS}))


def _load(cls, data: dict):
    """Ignore the fields of a later version, so that a user can go back to this one."""
    known = {field.name for field in fields(cls)}
    return cls(**{key: value for key, value in data.items() if key in known})


WINDOW_TTL_S = 30 * 86400
IDLE_TTL_S = 86400
ENVIRONMENT_IDLE_TTL_S = 1800
PENDING_TTL_S = 7 * 86400


@dataclass
class Conversation:
    store: Affinity
    scope: str
    key: str
    generation: int
    route: Route
    response: str
    prefix: str

    @property
    def window(self) -> int:
        """The context window that this conversation began with. 0: unknown. It outlives each account and route."""
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT tokens FROM windows WHERE scope=? AND conversation=?", (self.scope, self.key)
            ).fetchone()
        return row[0] if row else 0

    def keep_window(self, tokens: int) -> None:
        now = time.time()
        with self.store.transaction() as db:
            db.execute("DELETE FROM windows WHERE seen<?", (now - WINDOW_TTL_S,))
            db.execute("INSERT OR REPLACE INTO windows VALUES (?,?,?,?)", (self.scope, self.key, tokens, now))

    @property
    def newest(self) -> float:
        """When the latest request arrived that went on in this conversation. 0: unknown.

        A time in the future comes from before somebody set the clock back. It says nothing about the order."""
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT received FROM arrivals WHERE scope=? AND conversation=? AND received<=?",
                (self.scope, self.key, time.time()),
            ).fetchone()
        return row[0] if row else 0

    def finish(self, route, *, served, **fields):
        try:
            self.save(route, served=served, **fields)
        except _HealthWriteFailed:
            # The combined transaction rolled back before publication. Preserve the
            # established recovery order if only the secondary health write failed.
            self.save(route, **fields)
            self.store.note(route.account, success=True)

    def save(
        self,
        route: Route,
        *,
        received: float = 0,
        response: str | None = None,
        prefix: str | None = None,
        detach: bool = False,
        completed: Intent | None = None,
        forecast: tuple[str, int] | None = None,
        finished_work: bool | None = None,
        served: bool = False,
        resume_only: bool = False,
    ) -> None:
        """Compare-and-swap the owner and both indexes together, including across restarts."""
        response = self.response if response is None else response
        prefix = self.prefix if prefix is None else prefix
        ttl = ENVIRONMENT_IDLE_TTL_S if route.environment != "none" else IDLE_TTL_S
        values = (_dump(route), response, prefix, time.time() + ttl, self.scope, self.key)
        key = secrets.token_hex(32) if detach else self.key
        with self.store.transaction() as db:
            if not self.generation:
                db.execute("INSERT INTO routes VALUES (?,?,?,?,?,?,1)", values)
            else:
                updated = db.execute(
                    "UPDATE routes SET data=?, response=?, prefix=?, expires=?, generation=generation+1 "
                    "WHERE scope=? AND conversation=? AND generation=?",
                    (*values, self.generation),
                )
                if not updated.rowcount:
                    raise PoolError("pool_uncertain")
            if received:
                db.execute("DELETE FROM arrivals WHERE received<?", (time.time() - WINDOW_TTL_S,))
                db.execute(
                    "INSERT INTO arrivals VALUES (?,?,?) ON CONFLICT(scope,conversation) "
                    "DO UPDATE SET received=CASE WHEN arrivals.received>? THEN excluded.received "
                    "ELSE max(arrivals.received,excluded.received) END",
                    (self.scope, self.key, received, time.time()),
                )
            if completed is not None:
                # Commit the historical receipt pointer in the same transaction as
                # the live alias. Neither depends on the other's lifetime.
                if completed != self.route.intent or not completed.keyed:
                    raise PoolError("pool_uncertain")
                historical = replace(completed, resume_only=resume_only)
                db.execute(
                    "INSERT INTO completed VALUES (?,?,?,?)",
                    (self.scope, completed.fingerprint, _dump(historical), time.time() + replay.TTL),
                )
            if forecast is not None or finished_work is not None:
                from .placement import ACTIVE_SECONDS, expire_work

                now = time.time()
                expiry = now + ACTIVE_SECONDS
                if forecast is not None:
                    cohort, work = forecast
                    expire_work(db, now)
                    db.execute(
                        """INSERT INTO active_work VALUES (?,?,?,?,?,?,0,1)
                               ON CONFLICT(scope,conversation) DO UPDATE SET account=excluded.account,
                               work=CASE WHEN ? AND cohort=excluded.cohort THEN work ELSE excluded.work END,
                               expires=excluded.expires, cohort=excluded.cohort, replay=0, tentative=1""",
                        (self.scope, key, route.account, work, expiry, cohort, bool(route.placed_at)),
                    )
                elif finished_work:
                    db.execute(
                        "UPDATE active_work SET conversation=?, account=?, expires=?, replay=0, tentative=0 WHERE scope=? AND conversation=?",
                        (key, route.account, expiry, self.scope, self.key),
                    )
                else:
                    db.execute("DELETE FROM active_work WHERE scope=? AND conversation=?", (self.scope, self.key))
            if served:
                try:
                    self.store._note(db, route.account, success=True)
                except (sqlite3.Error, ValueError, TypeError) as exc:
                    raise _HealthWriteFailed from exc
            if detach:
                # A bare one-shot request has no stable conversation id. Its fingerprint
                # coordinates ambiguous attempts only. Keep the completed response
                # addressable without treating a later identical prompt as a follow-up.
                db.execute(
                    "UPDATE routes SET conversation=? WHERE scope=? AND conversation=?", (key, self.scope, self.key)
                )
                db.execute(
                    "UPDATE windows SET conversation=? WHERE scope=? AND conversation=?", (key, self.scope, self.key)
                )
            if route.pending != self.route.pending:
                db.execute("DELETE FROM pending WHERE scope=? AND conversation=?", (self.scope, key))
                db.executemany(
                    "INSERT INTO pending VALUES (?,?,?)", ((self.scope, key, call) for call in set(route.pending))
                )
        self.key = key
        self.generation += 1
        self.route, self.response, self.prefix = route, response, prefix


# SQLite closes the journal with each lock on POSIX, so a file that stays there disturbs nobody. On Windows a connection
# keeps a persistent journal open until it closes, and nobody can delete the file meanwhile. A gateway of an earlier
# version deletes it at each commit, and can finish its answers for hours beside this one after an update.
KEEP_JOURNAL = os.name != "nt"


def _keep_journal(db):
    """Do not create and delete the rollback journal for each commit, where that disturbs no other writer."""
    if KEEP_JOURNAL and db.execute("PRAGMA journal_mode").fetchone()[0] == "delete":
        db.execute("PRAGMA journal_mode=PERSIST")


def open_intents(root: Path) -> list[tuple[str, str, float]]:
    """Member account, receipt key and start of the wait for each unfinished turn. Reads only."""
    path = root / "affinity.sqlite3"
    if not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            found = db.execute("SELECT data FROM routes WHERE expires > ?", (time.time(),))
            rows = [json.loads(raw) for (raw,) in found]
    except sqlite3.Error:
        raise PoolError() from None
    return [(r["intent"]["account"], r["intent"]["receipt_key"], r.get("open_since", 0)) for r in rows if r["intent"]]


def known_member(root: Path, home: Path) -> tuple[str, str | None] | None:
    """Account and workspace that this home had when the pool last started. Reads only."""
    path = root / "affinity.sqlite3"
    if not path.is_file():
        return None
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            return db.execute("SELECT account,workspace FROM members WHERE home=?", (_home(home),)).fetchone()
    except sqlite3.Error:
        return None  # A database of 0.2.0 has no such table.


def _home(path: Path) -> str:
    return os.path.normcase(str(path))


@dataclass(frozen=True)
class Health:
    success: float = 0
    until: float = 0
    limits: int = 0
    failures: int = 0
    quarantined: bool = False


class Affinity:
    def __init__(self, root: Path):
        self.root = root
        self.path = root / "affinity.sqlite3"
        # BEGIN IMMEDIATE admits one writer. Queue local threads before they
        # open competing connections, leaving SQLite to coordinate processes.
        self._writer = threading.Lock()
        self._local = threading.local()
        make_directory(root, mode=0o700, parents=True, exist_ok=True)
        try:
            try:
                resolved = self.path.resolve(strict=True)
            except FileNotFoundError:
                if root.resolve() != root or self.path.is_symlink():
                    raise PoolError()
                # SQLite copies the database mode to its journal. O_EXCL avoids closing
                # an existing database descriptor while a sibling thread holds locks.
                with suppress(FileExistsError):
                    self.path.touch(mode=0o600, exist_ok=False)
                resolved = self.path.resolve(strict=True)
            if resolved != self.path:
                raise PoolError()
        except OSError as exc:
            raise PoolError() from exc
        uri = self.path.as_uri()
        if not uri.startswith("file:///"):
            # SQLite accepts the UNC server as part of the filename, but may reject a nonlocal URI authority.
            uri = "file:%2F%2F" + uri.removeprefix("file://")
        self._database_uri = uri + "?mode=rw"
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS routes(
                    data TEXT, response TEXT, prefix TEXT, expires REAL,
                    scope TEXT, conversation TEXT, generation INTEGER,
                    PRIMARY KEY(scope, conversation));
                CREATE TABLE IF NOT EXISTS pending(
                    scope TEXT, conversation TEXT, call TEXT, PRIMARY KEY(scope,conversation,call),
                    FOREIGN KEY(scope,conversation) REFERENCES routes(scope,conversation)
                        ON DELETE CASCADE ON UPDATE CASCADE);
                CREATE INDEX IF NOT EXISTS calls ON pending(scope,call);
                CREATE INDEX IF NOT EXISTS previous ON routes(scope, response);
                CREATE INDEX IF NOT EXISTS history ON routes(scope, prefix);
                CREATE INDEX IF NOT EXISTS expiry ON routes(expires);
                CREATE INDEX IF NOT EXISTS request_intents ON routes(scope,json_extract(data,'$.intent.fingerprint'))
                    WHERE json_extract(data,'$.intent.fingerprint') IS NOT NULL;
                CREATE TABLE IF NOT EXISTS arrivals(
                    scope TEXT, conversation TEXT, received REAL, PRIMARY KEY(scope, conversation));
                CREATE TABLE IF NOT EXISTS completed(
                    scope TEXT, fingerprint TEXT, intent TEXT, expires REAL,
                    PRIMARY KEY(scope,fingerprint));
                CREATE INDEX IF NOT EXISTS completed_expiry ON completed(expires);
                CREATE TABLE IF NOT EXISTS health(account TEXT PRIMARY KEY, data TEXT);
                CREATE TABLE IF NOT EXISTS members(home TEXT PRIMARY KEY, account TEXT, workspace TEXT);
                CREATE TABLE IF NOT EXISTS windows(
                    scope TEXT, conversation TEXT, tokens INTEGER, seen REAL, PRIMARY KEY(scope, conversation));
            """)
        for suffix in (".lock", ".retry.lock"):
            replay.remove_abandoned(root, suffix=suffix)

    @contextmanager
    def connected(self):
        """Keep the page cache for the transactions of one release, and the rollback journal where that is safe."""
        local = self._local
        if getattr(local, "pid", None) != os.getpid() or not getattr(local, "users", 0):
            db = None
            try:
                db = sqlite3.connect(self._database_uri, timeout=2, uri=True)
                # A sibling can hold the file during setup. The first transaction asks again.
                with suppress(sqlite3.OperationalError):
                    _keep_journal(db)
            except sqlite3.Error:
                if db is not None:
                    db.close()
                raise PoolError() from None
            local.db, local.pid, local.users = db, os.getpid(), 0
        local.users += 1
        try:
            yield
        finally:
            local.users -= 1
            if not local.users:
                local.db.close()
                del local.db

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        if not self._writer.acquire(timeout=2):
            raise PoolError()
        try:
            shared = getattr(self._local, "db", None) if getattr(self._local, "pid", None) == os.getpid() else None
            connection = (
                nullcontext(shared)
                if shared is not None
                else closing(sqlite3.connect(self._database_uri, timeout=2, uri=True))
            )
            with connection as db, db:
                db.execute("PRAGMA foreign_keys=ON")
                _keep_journal(db)
                db.execute("BEGIN IMMEDIATE")
                yield db
        except sqlite3.Error as exc:
            log.warning("The routes of the pool could not be read or saved: %s", exc)
            raise PoolError() from None
        finally:
            self._writer.release()

    def lookup(self, query, parameters):
        """A single indexed read on the other payer does not reserve its writer."""
        try:
            with closing(sqlite3.connect(self.path, timeout=2)) as db:
                return db.execute(query, parameters).fetchone()
        except sqlite3.Error as exc:
            raise PoolError() from exc

    def remember_members(self, members) -> None:
        """A later start needs the account of each home, also if somebody signs it out in between."""
        rows = [(_home(m.profile.codex_home), m.account, m.workspace) for m in members]
        with self.transaction() as db:
            db.executemany("INSERT OR REPLACE INTO members VALUES (?,?,?)", rows)

    def health(self, account: str) -> Health:
        with self.transaction() as db:
            row = db.execute("SELECT data FROM health WHERE account=?", (account,)).fetchone()
            return _load(Health, json.loads(row[0])) if row else Health()

    def note(
        self,
        account: str,
        *,
        success: bool = False,
        code: str | None = None,
        retry_after: float = 0,
        probe: bool = False,
    ) -> None:
        """Only a completed canary may thaw repeated quota refusals. Auth needs an operator."""
        with self.transaction() as db:
            self._note(db, account, success=success, code=code, retry_after=retry_after, probe=probe)

    @staticmethod
    def _note(db, account, *, success=False, code=None, retry_after=0, probe=False):
        row = db.execute("SELECT data FROM health WHERE account=?", (account,)).fetchone()
        old = _load(Health, json.loads(row[0])) if row else Health()
        now = time.time()
        if code in ("auth_error", "reauth_required"):
            new = replace(old, quarantined=True)
        elif old.quarantined:
            return
        elif success:
            if not probe and old.limits >= 2:
                return
            new = Health(success=now)
        else:
            limits = old.limits + int(code == "dot_worker_limit")
            base = 420 if limits >= 2 else 15
            # 0-20% positive jitter, with server Retry-After as a hard floor.
            exponent = max(0, old.failures - int(limits >= 2))
            delay = min(3600, base * 2 ** min(exponent, 8)) * (1 + secrets.randbelow(201) / 1000)
            until = max(old.until, now + max(delay, retry_after))
            if code == "dot_worker_limit":
                until = min(until, now + 3600)
            new = Health(old.success, until, limits, old.failures + 1)
        db.execute("INSERT OR REPLACE INTO health VALUES (?,?)", (account, _dump(new)))

    @staticmethod
    def tool_conversation(db, scope, explicit, prefixes, outputs, whole):
        owner = None
        # A changed or abbreviated transcript cannot make a live tool pause portable.
        for start in range(0, len(outputs), 500):
            chunk = outputs[start : start + 500]
            marks = ",".join("?" for _ in chunk)
            rows = db.execute(
                "SELECT DISTINCT conversation,prefix FROM pending JOIN routes USING(scope,conversation) "
                f"WHERE scope=? AND call IN ({marks})",
                (scope, *chunk),
            ).fetchall()
            if whole:
                # Each result comes with its call. Under another thread ID, or with an edited history, this is
                # separate work, and the original pause stays with its owner.
                rows = [r for r in rows if r[0] == explicit or (not explicit and r[1] in prefixes)]
            if rows:
                if len(rows) != 1 or (explicit and explicit != rows[0][0]):
                    raise PoolError("pool_replay_required")
                owner = explicit = rows[0][0]
        return owner

    def _resolve(
        self,
        scope: str,
        explicit: str,
        previous: str,
        prefixes: list[str],
        fallback: str,
        outputs: list[str],
        whole: bool,
    ) -> str:
        with self.transaction() as db:
            # Unfinished intents are recovery records even after the worker's idle TTL. An open tool call can still
            # get its result, and a jump of the clock proves no end: its route stays a week, so that it is not for ever.
            now = time.time()
            db.execute(
                "DELETE FROM routes WHERE expires <= ? AND json_extract(data,'$.intent') IS NULL "
                "AND (coalesce(json_array_length(data,'$.pending'),0) = 0 OR expires <= ? + "
                "CASE WHEN coalesce(json_extract(data,'$.environment'),'none')='none' THEN ? ELSE ? END)",
                # expires includes the idle lifetime. Measure the week from the save, including for legacy rows.
                (now, now - PENDING_TTL_S, IDLE_TTL_S, ENVIRONMENT_IDLE_TTL_S),
            )
            db.commit()
            explicit = self.tool_conversation(db, scope, explicit, prefixes, outputs, whole) or explicit
            if previous:
                rows = db.execute(
                    "SELECT conversation FROM routes WHERE scope=? AND response=? LIMIT 2", (scope, previous)
                ).fetchall()
                if len(rows) != 1 or (explicit and rows[0][0] != explicit):
                    raise PoolError("pool_replay_required")
                return rows[0][0]
            if explicit:
                return explicit
            # Longest exact transcript only. Never guess between identical histories.
            for end in range(len(prefixes), 0, -500):
                chunk = prefixes[max(0, end - 500) : end]
                marks = ",".join("?" for _ in chunk)
                rows = db.execute(
                    f"SELECT prefix,conversation FROM routes WHERE scope=? AND prefix IN ({marks})", (scope, *chunk)
                ).fetchall()
                if rows:
                    candidates = dict(rows)
                    tip = next(p for p in reversed(chunk) if p in candidates)
                    if sum(p == tip for p, _ in rows) != 1:
                        raise PoolError("pool_replay_required")
                    return candidates[tip]
            return fallback

    @contextmanager
    def lock(
        self, *, scope: str, deadline: float | None, fingerprint: str | None = None, owner_receipts=None, **aliases
    ) -> Iterator[Conversation | Intent]:
        # The request lock precedes the conversation lock. A retry may have no
        # current conversation at all (detached, expired, or since migrated).
        if not fingerprint:
            with self._conversation(scope=scope, deadline=deadline, **aliases) as conv:
                yield conv
            return
        timeout = 30 if deadline is None else max(0, min(30, deadline - time.monotonic()))
        with ExitStack() as held:
            try:
                # The gateway tries again as long as its client waits.
                wait = min(timeout, replay.OWNER_WAIT_S)
                held.enter_context(replay.owned(self.root, fingerprint, wait, suffix=".retry.lock"))
            except Timeout:
                error = replay.same_request(PoolError())
                # A failed-over member may retain a receipt for this fingerprint. Only the
                # affinity pointer identifies which writer can publish the current answer.
                with self.transaction() as db:
                    rows = db.execute(
                        "SELECT json_extract(data, '$.intent.account'), json_extract(data, '$.intent.receipt_key') "
                        "FROM routes WHERE scope=? AND json_extract(data, '$.intent.fingerprint')=? LIMIT 2",
                        (scope, fingerprint),
                    ).fetchall()
                    if not rows:
                        rows = db.execute(
                            "SELECT json_extract(intent, '$.account'), json_extract(intent, '$.receipt_key') "
                            "FROM completed WHERE scope=? AND fingerprint=? AND expires>?",
                            (scope, fingerprint, time.time()),
                        ).fetchall()
                error.owner_receipts = tuple(
                    (member, key)
                    for member, key in (owner_receipts() if owner_receipts else ())
                    if rows == [(member.account, key)]
                )
                error.wait_key = self.root, fingerprint, ".retry.lock"
                raise error from None
            with self.transaction() as db:
                db.execute("DELETE FROM completed WHERE expires <= ?", (time.time(),))
                row = db.execute(
                    "SELECT intent FROM completed WHERE scope=? AND fingerprint=?", (scope, fingerprint)
                ).fetchone()
            if row:
                intent = _load(Intent, json.loads(row[0]))
                if not intent.keyed or intent.fingerprint != fingerprint:
                    raise PoolError("pool_uncertain")
                yield intent
            else:
                with self._conversation(scope=scope, deadline=deadline, **aliases) as conv:
                    yield conv

    @contextmanager
    def _conversation(
        self,
        *,
        scope: str,
        revision: str,
        explicit: str,
        previous: str,
        prefixes: list[str],
        outputs: list[str],
        fallback: str,
        deadline: float | None,
        whole: bool = False,
    ) -> Iterator[Conversation]:
        # Resolve aliases twice so that a concurrent resume cannot consume an old response.
        args = scope, explicit, previous, prefixes, fallback, outputs, whole
        key = self._resolve(*args)
        timeout = 30 if deadline is None else max(0, min(30, deadline - time.monotonic()))
        with ExitStack() as held:
            try:
                held.enter_context(replay.owned(self.root, digest(scope, key), timeout))
            except Timeout:
                raise PoolError() from None
            if self._resolve(*args) != key:
                raise PoolError("pool_replay_required")
            with self.transaction() as db:
                row = db.execute(
                    "SELECT generation,data,response,prefix FROM routes WHERE scope=? AND conversation=?", (scope, key)
                ).fetchone()
            if row:
                generation, raw, response, prefix = row
                data = json.loads(raw)
                if data["intent"]:
                    data["intent"] = _load(Intent, data["intent"])
                data["pending"] = tuple(data["pending"])
                route = _load(Route, data)
                # The caller settles an open turn first, also one of an earlier pool configuration.
                if route.revision != revision and not route.intent:
                    if previous or not explicit or (route.pending and not whole) or route.environment != "none":
                        raise PoolError("pool_replay_required")
                    # Preserve only proof of an old conversation. No obsolete member may be selected.
                    route = Route(route.revision, replayable=route.replayable)
            else:
                generation, route, response, prefix = 0, Route(revision), "", ""
            yield Conversation(self, scope, key, generation, route, response, prefix)

    def forget(self, scope: str, fingerprint: str) -> None:
        """Drop the pointer to a finished request. Its receipt holds nothing any more."""
        with self.transaction() as db:
            db.execute("DELETE FROM completed WHERE scope=? AND fingerprint=?", (scope, fingerprint))

    def clear_quarantine(self, account: str) -> None:
        # Retain the last admission evidence, including any independent quota hold.
        with self.transaction() as db:
            row = db.execute("SELECT data FROM health WHERE account=?", (account,)).fetchone()
            if row:
                state = replace(_load(Health, json.loads(row[0])), quarantined=False)
                db.execute("UPDATE health SET data=? WHERE account=?", (_dump(state), account))
