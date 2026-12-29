# SPDX-License-Identifier: 0BSD
"""Process-local index of the complete analytics lines used for pool placement."""

import hashlib
import json
import math
import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from weakref import WeakValueDictionary, finalize

from . import analytics, dot_limits


def _stamp(value):
    try:
        instant = datetime.fromisoformat(value)
        return (instant if instant.tzinfo else instant.replace(tzinfo=UTC)).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _metadata(stream):
    # Always ask the open file. For a path, Windows reports the time of creation as ctime, and for an open file
    # the time of the last change. The two differ from the first append on.
    stat = os.fstat(stream.fileno())
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@dataclass(frozen=True)
class Cursor:
    file: int
    metadata: tuple
    skip: int
    end: int
    last_size: int
    last_hash: bytes


def _same_prefix(before, after):
    return before == after or (before[:2] == after[:2] and before[2] < after[2])


def _digest(value):
    return hashlib.sha256(value).digest()


def _text(value):
    return value if isinstance(value, str) else None


def _record(file, pos, raw):
    if not raw.strip():
        return None
    try:
        row = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        row = None
    bad = not isinstance(row, dict)
    if bad:
        row = {}
    analytics._normalize_record(row)
    key = analytics._ledger_identity(row)
    signature = None
    if key is not None:
        key = _digest(json.dumps(key).encode())
        if row.get("status") != "started":
            # Analytics ignores append time when comparing two terminal records.
            signature = _digest(json.dumps({k: v for k, v in row.items() if k != "ts"}, sort_keys=True).encode())
    tokens = row.get("total_tokens")
    if type(tokens) is not int or tokens < 0:
        tokens = None
    elif tokens >= 1 << 63:
        tokens = str(tokens)
    return (
        file,
        pos,
        key,
        signature,
        bad,
        _stamp(row.get("ts")),
        _stamp(row.get("turn_started_at")),
        _text(row.get("plane")),
        _text(row.get("status")),
        _text(row.get("error_code")),
        _text(row.get("server_notice")),
        bool(row.get("probe")),
        bool(row.get("usage_known")),
        bool(row.get("estimated_tokens")),
        tokens,
        _text(row.get("model")),
        row["client"],
        _text(row.get("client_scope")),
    )


class LedgerIndex:
    def __init__(self, home):
        self.ledger = analytics.AnalyticsLedger(home)
        self.lock = threading.Lock()
        # An unnamed SQLite database is private and automatically removed. Only routing
        # columns and equality digests enter it, never the full record or client text.
        self.db = sqlite3.connect("", check_same_thread=False)
        self.close = finalize(self, self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA cache_size=-512;
            PRAGMA temp_store=FILE;
            CREATE TABLE sources(file INTEGER PRIMARY KEY, ord INTEGER, base INTEGER);
            CREATE TABLE events(file INTEGER, pos INTEGER, identity BLOB, signature BLOB, bad INTEGER,
                at REAL, opened REAL, plane TEXT, status TEXT, error_code TEXT, server_notice TEXT, probe INTEGER,
                usage_known INTEGER, estimated_tokens INTEGER, total_tokens, model TEXT, client TEXT, client_scope TEXT);
            CREATE INDEX by_file ON events(file,pos);
            CREATE INDEX by_stamp ON events(at);
            CREATE INDEX by_identity ON events(identity) WHERE identity IS NOT NULL;
        """)
        self.cursors = {}
        self.next_file = 0
        self.revision = 0
        self.rebuilt = self.rewritten = 0
        self.full = False
        self.total = 0

    def _scan(self, stream, file, stop, end, last_size=0, last_hash=b""):
        while stream.tell() < stop:
            line = stream.readline(stop - end)
            if not line.endswith(b"\n"):
                break
            record = _record(file, end, line)
            if record:
                self.db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", record)
            end += len(line)
            last_size, last_hash = len(line), _digest(line)
        return end, last_size, last_hash

    @staticmethod
    def _start(stream, skip, stop):
        if not skip:
            stream.seek(0)
            return 0
        stream.seek(skip - 1)
        skipped = stream.readline(stop - skip + 1)
        # Keep discarding the partial first line until its terminating newline arrives.
        return stream.tell() if skipped.endswith(b"\n") else skip - 1

    def _read_file(self, path, meta, prior, skip):
        with path.open("rb") as stream:
            if not _same_prefix(meta, _metadata(stream)):
                raise OSError("Analytics file changed while opening")
            append = prior and _same_prefix(prior.metadata, meta)
            if append and prior.last_size:
                stream.seek(prior.end - prior.last_size)
                append = _digest(stream.read(prior.last_size)) == prior.last_hash
            if append and meta == prior.metadata and skip == prior.skip:
                return prior, False
            file = prior.file if prior else self.next_file
            if prior is None:
                self.next_file += 1
            if append and skip < prior.skip:
                # The capped router needed only a tail. Fill the missing prefix if
                # the worker router now needs the entire window, retaining that tail.
                first = self.db.execute("SELECT min(pos) FROM events WHERE file=?", (file,)).fetchone()[0]
                if first is None:
                    append = False
                else:
                    begin = self._start(stream, skip, first)
                    self._scan(stream, file, first, begin)
            if append:
                end, last_size, last_hash = prior.end, prior.last_size, prior.last_hash
                stream.seek(end)
                if skip > prior.skip:
                    self.db.execute("DELETE FROM events WHERE file=? AND pos<?", (file, skip))
                if skip > end:
                    end, last_size, last_hash = self._start(stream, skip, meta[2]), 0, b""
            else:
                self.db.execute("DELETE FROM events WHERE file=?", (file,))
                end, last_size, last_hash = self._start(stream, skip, meta[2]), 0, b""
            end, last_size, last_hash = self._scan(stream, file, meta[2], end, last_size, last_hash)
            after = _metadata(stream)
            if after != meta:
                # Appends beyond our original EOF belong to the next snapshot. A
                # replacement, truncation or changed boundary invalidates this scan.
                if not _same_prefix(meta, after):
                    raise OSError("Analytics file changed while reading")
                if last_size:
                    stream.seek(end - last_size)
                    if _digest(stream.read(last_size)) != last_hash:
                        raise OSError("Analytics boundary changed while reading")
        return Cursor(file, meta, skip, end, last_size, last_hash), not append

    def _manifest(self):
        _, paths = self.ledger._paths()
        manifest = []
        for path in paths:
            with path.open("rb") as stream:
                manifest.append((path, _metadata(stream)))
        return manifest

    def unread(self):
        """The bytes that the next refresh has to parse."""
        cursors = self.cursors
        return sum(
            max(0, path.stat().st_size - (cursors[path].end if path in cursors else 0))
            for path in self.ledger._paths()[1]
        )

    def refresh(self, capped):
        # A new segment during the read makes this pass incomplete. What it read stays, and the next pass is short.
        if not any(self._pass(capped) for _ in range(3)):
            raise OSError("Analytics files rotated while reading")

    def _pass(self, capped):
        self.full |= not capped
        max_bytes = 0 if self.full else 256 * 1024
        manifest = self._manifest()
        total = sum(meta[2] for _, meta in manifest)
        cutoff = max(0, total - max_bytes) if max_bytes else 0
        cursors = {}
        changed = rewritten = False
        complete = True
        paths = [path for path, _ in manifest]
        reordered = list(self.cursors) != paths
        base = 0
        with self.db:
            metadata_changed = False
            for order, (path, meta) in enumerate(manifest):
                skip = min(meta[2], max(0, cutoff - base))
                prior = self.cursors.get(path)
                current, replaced = self._read_file(path, meta, prior, skip)
                cursors[path] = current
                metadata_changed |= current != prior
                changed |= (
                    replaced or prior is None or current.end != prior.end or current.metadata[2] != prior.metadata[2]
                )
                rewritten |= bool(prior and replaced)
                if metadata_changed or reordered:
                    self.db.execute("INSERT OR REPLACE INTO sources VALUES (?,?,?)", (current.file, order, base))
                base += meta[2]
            for path in self.cursors.keys() - cursors.keys():
                file = self.cursors[path].file
                self.db.execute("DELETE FROM events WHERE file=?", (file,))
                self.db.execute("DELETE FROM sources WHERE file=?", (file,))
                rewritten = changed = True
            if metadata_changed or reordered:
                after = self._manifest()
                complete = len(manifest) == len(after) and all(
                    path == other and _same_prefix(meta, current)
                    for (path, meta), (other, current) in zip(manifest, after)
                )
        self.cursors = cursors
        if changed or reordered:
            self.revision += 1
        if rewritten or reordered:
            self.rebuilt = self.revision
        if rewritten:
            self.rewritten = self.revision
        self.total = total
        return complete


class History:
    """The worker and capped views reconcile the same physical records with different coverage."""

    def __init__(self, index, capped):
        self.index = index
        self.db = index.db
        self.table = "capped_turns" if capped else "worker_turns"
        self.built = None
        self.high_water = 0
        self.counter = None
        self.last_time = -math.inf
        self.border = -math.inf
        self.usage_key = None
        self.sample_key = None
        self.calibration = {}

    def resolve(self, capped, now):
        # The capped reader applies its byte and time limits before reconciling attempts.
        # The Dot reader needs the first terminal and first start across the retained files.
        if self.built == self.index.revision and (not capped or self.last_time <= now < self.border):
            return
        incremental = not capped and self.built is not None and self.built >= self.index.rebuilt
        after = self.high_water if incremental else None
        with self.db:
            # DDL does not start a Python sqlite3 transaction. Keep both the new
            # representatives and their indexes atomic on temporary disk failure.
            self.db.execute("BEGIN")
            if incremental:
                keys = "SELECT identity FROM events WHERE rowid>? AND identity IS NOT NULL"
                # A previously published terminal can acquire an earlier start or a
                # conflicting copy. Recalculate its window from the local index.
                previous = self.db.execute(
                    f"""SELECT 1 FROM {self.table} WHERE identity IN ({keys})
                    AND (status IS NOT 'started' OR usage_known AND total_tokens>0
                    OR error_code IS NOT NULL OR server_notice IS NOT NULL) LIMIT 1""",
                    (self.high_water,),
                ).fetchone()
                if previous:
                    after = None
                self.db.execute(f"DELETE FROM {self.table} WHERE identity IN ({keys})", (self.high_water,))
                selection = f"""events.rowid IN (
                    SELECT rowid FROM events WHERE rowid>? UNION SELECT rowid FROM events WHERE identity IN ({keys}))"""
                statement = f"INSERT INTO {self.table}"
                args = (self.high_water, self.high_water)
            else:
                self.db.execute(f"DROP TABLE IF EXISTS {self.table}")
                statement = f"CREATE TABLE {self.table} AS"
                selection = "base + pos >= ? AND (NOT ? OR bad OR at >= ?)"
                args = (max(0, self.index.total - 256 * 1024) if capped else 0, capped, now - 3600)
            self.db.execute(
                f"""{statement}
                WITH selected AS (
                    SELECT events.*, events.rowid AS seq, ord, coalesce(identity,events.rowid) AS attempt
                    FROM events JOIN sources USING(file) WHERE {selection}
                ), ranked AS (
                    SELECT *, row_number() OVER pick AS priority,
                        first_value(CASE WHEN status='started' THEN at END) OVER starts AS started,
                        min(signature) OVER group_rows != max(signature) OVER group_rows AS conflict
                    FROM selected
                    WINDOW group_rows AS (PARTITION BY attempt),
                        pick AS (group_rows ORDER BY status IS 'started', ord,pos),
                        starts AS (group_rows ORDER BY status IS 'started' DESC, ord,pos)
                )
                SELECT seq,identity,ord,pos,at,plane,status,error_code,server_notice,probe,usage_known,
                       estimated_tokens,total_tokens,model,client,client_scope,bad, conflict,
                       CASE WHEN error_code IS ? THEN at ELSE min(at,coalesce(started,opened,at)) END AS began
                FROM ranked WHERE priority=1""",
                (*args, dot_limits.WORKER),
            )
            if not incremental:
                self.db.execute(f"CREATE INDEX {self.table}_time ON {self.table}(at,ord,pos)")
                self.db.execute(f"CREATE INDEX {self.table}_open ON {self.table}(began,at,ord,pos)")
                self.db.execute(f"CREATE INDEX {self.table}_seq ON {self.table}(seq)")
                self.db.execute(
                    f"CREATE INDEX {self.table}_attempt ON {self.table}(identity) WHERE identity IS NOT NULL"
                )
                self.db.execute(f"CREATE INDEX {self.table}_gaps ON {self.table}(seq) WHERE bad OR conflict")
            self.incomplete = bool(
                self.db.execute(f"SELECT 1 FROM {self.table} WHERE bad OR conflict LIMIT 1").fetchone()
            )
        self.high_water = self.db.execute("SELECT coalesce(max(rowid),0) FROM events").fetchone()[0]
        self.built = self.index.revision
        self.sample_key = None
        return after

    def can_extend(self, after, now):
        # Late turns must be charged where they opened; new refusals can change the
        # synthetic recovery markers. Replay the indexed projection in those cases.
        return not self.db.execute(
            f"""SELECT 1 FROM {self.table} INDEXED BY {self.table}_seq
            WHERE seq>? AND at<=? AND (began<=? OR error_code=? OR server_notice=?) LIMIT 1""",
            (after, now, self.counter.through, dot_limits.WORKER, dot_limits.WORKER),
        ).fetchone()

    def time_border(self, now, spans, *, capped=False):
        # The cutoff precedes deduplication in capped ledgers: an older duplicate
        # aging out can expose its successor, including one with an earlier timestamp.
        table = "events" if capped else self.table
        future = self.db.execute(f"SELECT min(at) FROM {table} WHERE at>?", (now,)).fetchone()[0]
        borders = [future or math.inf]
        for seconds in spans:
            first = self.db.execute(f"SELECT min(at) FROM {table} WHERE at>=?", (now - seconds,)).fetchone()[0]
            if first is not None:
                borders.append(math.nextafter(first + seconds, math.inf))
        return min(borders)

    def timeline(self, now, *, since, worker_turns=False, after=0):
        columns = "at,began,plane,status,error_code,server_notice,probe,usage_known,estimated_tokens,total_tokens,model"
        plane = ""
        order = "at,ord,pos"
        args = [since, now, after]
        if worker_turns:
            plane = " AND plane IN (" + ",".join("?" for _ in dot_limits.WORKER_PLANES) + ")"
            args.extend(dot_limits.WORKER_PLANES)
            order = "began,at,ord,pos"
        index_hint = f"INDEXED BY {self.table}_seq" if after else ""
        for record in self.db.execute(
            f"SELECT {columns} FROM {self.table} {index_hint} WHERE at BETWEEN ? AND ? AND seq>?{plane} ORDER BY {order}",
            args,
        ):
            row = dict(record)
            if isinstance(row["total_tokens"], str):
                row["total_tokens"] = int(row["total_tokens"])
            if worker_turns:
                yield row["began"], row, row["at"]
            else:
                yield row["at"], row

    def sample(self, now, planes, model, client, scope):
        key = tuple(planes), model, client, scope
        if key != self.sample_key:
            matches = self.db.execute(
                f"SELECT total_tokens FROM {self.table} WHERE at BETWEEN ? AND ? AND plane IN ("
                + ",".join("?" for _ in planes)
                + """) AND status='completed' AND usage_known AND NOT estimated_tokens
                AND NOT probe AND total_tokens>0 AND model=? AND client=? AND (? IS NULL OR client_scope=?)
                ORDER BY at DESC,ord DESC,pos DESC LIMIT 8""",
                (now - 3600, now, *planes, model, client, scope, scope),
            )
            self.samples = [int(r[0]) for r in matches][::-1]
            self.sample_key = key
        return self.samples.copy()


# Two credit routers (or listeners) in one process can observe the same account.
# Entries disappear when the last gateway drops its reference.
_indexes = WeakValueDictionary()
_views = WeakValueDictionary()
_registry_lock = threading.Lock()


def _after_fork():
    global _indexes, _views, _registry_lock
    _indexes, _views, _registry_lock = WeakValueDictionary(), WeakValueDictionary(), threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def local_history(home, capped):
    with _registry_lock:
        history = _views.get((home, capped))
        if history is None:
            index = _indexes.get(home)
            if index is None:
                index = _indexes[home] = LedgerIndex(home)
            history = _views[home, capped] = History(index, capped)
        return history
