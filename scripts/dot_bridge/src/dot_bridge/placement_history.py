# SPDX-License-Identifier: 0BSD
"""Process-local index of the complete analytics records used for pool placement."""

import hashlib
import json
import math
import os
import sqlite3
import tempfile
import threading
from bisect import bisect_right
from copy import copy
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from weakref import WeakValueDictionary, finalize

from . import analytics, dot_limits


def _stamp(value):
    try:
        instant = datetime.fromisoformat(value)
        return (instant if instant.tzinfo else instant.replace(tzinfo=UTC)).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


@dataclass(frozen=True)
class Cursor:
    file: int
    metadata: tuple
    skip: int
    end: int
    last_size: int
    last_hash: bytes
    proof: bytes | None = None
    recheck: bool = False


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
        self.segment_order = None
        self.next_file = 0
        self.revision = 0
        self.rebuilt = self.rewritten = 0
        self.full = False
        self.total = 0

    def _scan(self, stream, file, stop, end, last_size=0, last_hash=b"", *, skip=0, sealed=False, digest=None):
        while stream.tell() < stop:
            line = stream.readline(stop - end)
            if not line:
                raise OSError("Analytics file ended before the observed size")
            if digest is not None:
                digest.update(line)
            partial = not line.endswith(b"\n")
            # Replay accepts a complete final JSON object without a delimiter.
            # Leave a torn active append pending until the writer finishes it.
            pending = partial and not sealed
            if (partial and end < skip) or (pending and not line.rstrip().endswith(b"}")):
                break
            record = _record(file, end, line) if end >= skip else None
            if pending and record and record[4]:  # Malformed JSON.
                break
            if record:
                self.db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", record)
            end += len(line)
            last_size, last_hash = len(line), _digest(line)
        return end, last_size, last_hash

    @staticmethod
    def _start(stream, skip, stop, digest=None):
        if not skip:
            stream.seek(0)
            return 0
        stream.seek(skip - 1)
        skipped = stream.readline(stop - skip + 1)
        if digest is not None:
            digest.update(skipped)
        # Keep discarding the partial first line until its terminating newline arrives.
        return stream.tell() if skipped.endswith(b"\n") else skip - 1

    def _same_prefix(self, path, before, after):
        # Only the active ledger grows by append. A changed retained segment
        # may have been repaired anywhere, including during the current scan.
        return before == after or (path == self.ledger.ledger_path and before[:2] == after[:2] and before[2] < after[2])

    @staticmethod
    def _tick_ended(path, meta):
        # A later change time on the same filesystem proves the segment's
        # write tick ended. Wall-clock precision cannot establish this.
        try:
            with tempfile.TemporaryFile(dir=path.parent) as witness:
                device, _, _, _, changed = analytics.ledger_metadata(witness)
            return device == meta[0] and changed > meta[4]
        except OSError:
            return False

    def _read_file(self, path, meta, prior, skip):
        sealed = path != self.ledger.ledger_path
        if (
            sealed
            and prior
            and prior.metadata == meta
            and prior.skip == skip
            and meta[1]
            and meta[4]
            and not prior.recheck
        ):
            return prior, False
        with path.open("rb") as stream:
            if not self._same_prefix(path, meta, analytics.ledger_metadata(stream)):
                raise OSError("Analytics file changed while opening")
            # Without a file ID and change time, an unchanged tail cannot identify a repaired prefix.
            append = prior and meta[1] and meta[4] and self._same_prefix(path, prior.metadata, meta)
            recent = sealed and meta[1] and meta[4] and analytics.recent_change(meta[4])
            if recent and self._tick_ended(path, meta):
                recent = False
            # If the byte budget moves, cover the new range before verifying the
            # retained rows. A correction during backfill must invalidate the next read.
            proof = None
            if append and sealed and skip != prior.skip and skip < meta[2]:
                proof = analytics.segment_digest(stream, skip)
            # A read on NTFS can advance only the change time. Verify the indexed
            # range before retaining rows under the new metadata.
            if (
                sealed
                and prior
                and prior.proof is not None
                and meta[1]
                and meta[4]
                and prior.metadata[:4] == meta[:4]
                and skip == prior.skip
            ):
                if analytics.segment_digest(stream, skip) == prior.proof:
                    after = analytics.ledger_metadata(stream)
                    if after[:4] != meta[:4]:
                        raise OSError("Analytics file changed during verification")
                    return replace(prior, metadata=after, recheck=bool(recent or after != meta)), False
                append = False
            if append and prior.recheck and prior.proof is not None:
                # The first read after a same-tick edit may come long after the file was closed.
                append = analytics.segment_digest(stream, prior.skip) == prior.proof
            elif append and prior.last_size:
                stream.seek(prior.end - prior.last_size)
                boundary = stream.read(prior.last_size)
                # More bytes can invalidate an object previously accepted at EOF.
                append = _digest(boundary) == prior.last_hash and (meta == prior.metadata or boundary.endswith(b"\n"))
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
                    self._scan(stream, file, first, begin, skip=skip)
            digest = None
            if append:
                end, last_size, last_hash = prior.end, prior.last_size, prior.last_hash
                stream.seek(end)
                if skip > prior.skip:
                    self.db.execute("DELETE FROM events WHERE file=? AND pos<?", (file, skip))
                if skip > end:
                    end, last_size, last_hash = self._start(stream, skip, meta[2]), 0, b""
            else:
                self.db.execute("DELETE FROM events WHERE file=?", (file,))
                # Hash exactly the bytes being indexed, including the boundary of a capped read.
                if sealed and meta[1] and meta[4] and skip < meta[2]:
                    digest = hashlib.sha256()
                end, last_size, last_hash = self._start(stream, skip, meta[2], digest), 0, b""
            end, last_size, last_hash = self._scan(
                stream, file, meta[2], end, last_size, last_hash, skip=skip, sealed=sealed, digest=digest
            )
            if digest is not None:
                proof = digest.digest()
                # If the clock crossed the boundary during the initial scan,
                # finish verifying that snapshot before publishing its identity.
                if recent and self._tick_ended(path, meta):
                    if analytics.segment_digest(stream, skip) != proof:
                        raise OSError("Analytics file changed during verification")
                    recent = False
            after = analytics.ledger_metadata(stream)
            if digest is not None and after[:4] == meta[:4] and after != meta:
                # NTFS can advance change time on read. Keep the parsed rows and
                # verify their digest once under the new stamp in case a writer raced us.
                meta, recent = after, True
            elif after != meta:
                # Appends beyond our original EOF belong to the next snapshot. A
                # replacement, truncation or changed boundary invalidates this scan.
                if not self._same_prefix(path, meta, after):
                    raise OSError("Analytics file changed while reading")
                if last_size:
                    stream.seek(end - last_size)
                    if _digest(stream.read(last_size)) != last_hash:
                        raise OSError("Analytics boundary changed while reading")
        return Cursor(file, meta, skip, end, last_size, last_hash, proof, bool(recent and proof)), not append

    def _paths(self):
        # Numbered segments keep their order. Deferred files sort by mtime,
        # so always let the ledger order those. Publish the cache as one pair:
        # unread() may run concurrently with refresh().
        order = self.segment_order
        if order is not None and self.ledger.ledger_path.exists():
            names = {
                n for n in os.listdir(self.ledger.state_dir) if n.startswith("analytics.") and n.endswith(".jsonl")
            }
            if names == order[0]:
                return order[1]
        segments, paths = self.ledger._paths()
        if len(paths) == len(segments) + 1 and paths[-1] == self.ledger.ledger_path and paths[:-1] == segments:
            self.segment_order = frozenset(p.name for p in paths), tuple(paths)
        else:
            self.segment_order = None
        return paths

    def _manifest(self):
        manifest = []
        for path in self._paths():
            with path.open("rb") as stream:
                manifest.append((path, analytics.ledger_metadata(stream)))
        return manifest

    def unread(self):
        """The bytes that the next refresh has to parse."""
        cursors = self.cursors
        return sum(
            max(0, path.stat().st_size - (cursors[path].end if path in cursors else 0)) for path in self._paths()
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
                    path == other and self._same_prefix(path, meta, current)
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


# Keep checkpoints strictly before an opening time. Turns tied at that time
# must still be ordered by completion, file and byte offset after an append.
class WorkerCounter(dot_limits.WorkerUsage):
    def __init__(self, now):
        super().__init__()
        self.as_of = now
        self.visited = -math.inf
        self.steps = 0
        self.checkpoints = []

    def reset(self):
        super().reset()
        self.first_charge = None

    def add(self, at, row, finished, now):
        if self.steps >= 32 and max(self.through, self.visited) < at:
            state = copy(self)
            # Samples are append-only up to this point. Keep their length once,
            # even when a history contains many refusal windows.
            state.samples = state.checkpoints = ()
            self.checkpoints.append((at, state, len(self.samples)))
            self.steps = 0
        super().add(at, row, finished, now)
        if self.start is not None and self.first_charge is None:
            self.first_charge = at, finished, row["ord"], row["pos"]
        self.visited = at
        self.steps += 1

    def rewind(self, opened, now):
        stop = bisect_right(self.checkpoints, opened, key=lambda item: item[0])
        if not stop:
            return -math.inf, WorkerCounter(now)
        del self.checkpoints[stop:]
        lower, saved, samples = self.checkpoints[-1]
        counter = copy(saved)
        counter.steps = 0
        counter.samples = self.samples if samples == len(self.samples) else self.samples[:samples]
        counter.checkpoints = self.checkpoints
        return lower, counter


MARKER_FIELDS = ("first_hit_at", "last_recovery_first_hit_at", "last_named_reset_at", "reset_at")
_WORKER_PLANES = "(" + ",".join(repr(p) for p in dot_limits.WORKER_PLANES) + ")"
_WORKER_HIT = f"(error_code='{dot_limits.WORKER}' OR server_notice='{dot_limits.WORKER}') AND NOT probe"
_WORKER_SUCCESS = f"""plane IN {_WORKER_PLANES} AND status='completed'
                     AND NOT probe AND coalesce(server_notice,'')='' AND coalesce(error_code,'')=''"""


class History:
    """The worker and capped views reconcile the same physical records with different coverage."""

    def __init__(self, index, capped):
        self.index = index
        self.db = index.db
        self.table = "capped_turns" if capped else "worker_turns"
        self.future = math.inf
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
            return self.high_water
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
                       CASE WHEN error_code IS ? THEN at ELSE min(at,coalesce(
                           CASE WHEN status IS NOT 'started' THEN started END,opened,at)) END AS began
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
                if not capped:
                    for name, predicate in (("hits", _WORKER_HIT), ("success", _WORKER_SUCCESS)):
                        self.db.execute(
                            f"CREATE INDEX {self.table}_{name} ON {self.table}(at,ord,pos) WHERE {predicate}"
                        )
            self.incomplete = bool(
                self.db.execute(f"SELECT 1 FROM {self.table} WHERE bad OR conflict LIMIT 1").fetchone()
            )
        self.high_water = self.db.execute("SELECT coalesce(max(rowid),0) FROM events").fetchone()[0]
        self.built = self.index.revision
        self.sample_key = None
        return after

    def evidence_rows(self, now):
        """The first hit of the last refusal streak, its last hit, and the successes bracketing them."""

        def select(predicate, bounds="", args=(), reverse=True):
            order = "at DESC,ord DESC,pos DESC" if reverse else "at,ord,pos"
            record = self.db.execute(
                f"""SELECT at,ord,pos,status,error_code,server_notice,plane FROM {self.table}
                    WHERE {predicate} AND at BETWEEN ? AND ? {bounds} ORDER BY {order} LIMIT 1""",
                (now - 7 * 86400, now, *args),
            ).fetchone()
            return dict(record) if record else None

        def position(row):
            return row["at"], row["ord"], row["pos"]

        if now <= 7 * 86400:
            # The legacy plane initializes its timestamps to zero.
            return self.timeline(now, since=now - 7 * 86400)
        last = select(_WORKER_HIT)
        success = select(_WORKER_SUCCESS)
        if last is None:
            return [(success["at"], success)] if success else []
        before = select(_WORKER_SUCCESS, "AND (at,ord,pos)<(?,?,?)", position(last))
        # A hit at the same timestamp as a success does not keep the next
        # later hit in that streak (_plane compares timestamps inclusively).
        first = select(_WORKER_HIT, "AND at>?", (before["at"] if before else -math.inf,), reverse=False)
        rows = {position(r): r for r in (before, first, last, success) if r}
        return [(key[0], rows[key]) for key in sorted(rows)]

    def earliest_append(self, after, now):
        return self.db.execute(
            f"""SELECT min(began) FROM {self.table} INDEXED BY {self.table}_seq
                WHERE seq>? AND at<=? AND plane IN {_WORKER_PLANES}""",
            (after, now),
        ).fetchone()[0]

    def worker_usage(self, after, markers, now):
        if after is None:
            self.counter = WorkerCounter(now)
            return dot_limits._worker_usage(
                (),
                dict(zip(MARKER_FIELDS, markers)),
                now,
                ordered_turns=self.timeline(now, since=-math.inf, worker_turns=True),
                counter=self.counter,
            )

        counter = self.counter
        opened = self.earliest_append(after, now)
        opened = math.inf if opened is None else opened
        # Markers precede all real turns at their opening time. Rewind past
        # removed markers too when a refusal streak or named reset changes.
        changed = [_stamp(t) for old, new in zip(self.usage_key, markers) if old != new for t in (old, new) if t]
        if counter.next_marker <= now:
            changed.append(counter.next_marker)
        if changed or opened <= max(counter.through, counter.visited):
            lower, self.counter = counter.rewind(min([opened, *changed]), now)
            self.advance_hour(self.counter, now, lower, after)
            self.counter.next_marker = math.inf
            remaining = {field: t for field, t in zip(MARKER_FIELDS, markers) if t and _stamp(t) >= lower}
            return dot_limits._worker_usage(
                (),
                remaining,
                now,
                counter=self.counter,
                ordered_turns=self.timeline(now, since=-math.inf, worker_turns=True, opened_since=lower),
            )

        self.advance_hour(counter, now, math.inf, after)
        for at, row, finished in self.timeline(now, since=-math.inf, worker_turns=True, after=after):
            counter.add(at, row, finished, now)
        return counter.summary(now)

    def advance_hour(self, counter, now, lower, after):
        # A checkpoint's recent total belongs to its active window and opening
        # prefix. Subtract only completions that have since left the last hour.
        if now - 3600 >= counter.as_of:
            counter.recent = 0
        elif counter.recent and now > counter.as_of:
            expired = self.db.execute(
                f"""SELECT * FROM {self.table} INDEXED BY {self.table}_time WHERE at>? AND at<=?
                    AND seq<=? AND (began,at,ord,pos)>=(?,?,?,?) AND began<?
                    AND plane IN {_WORKER_PLANES}""",
                (counter.as_of - 3600, now - 3600, after, *counter.first_charge, lower),
            )
            charge = dot_limits.WorkerUsage()
            for row in expired:
                charge.reset()
                row = dict(row)
                if isinstance(row["total_tokens"], str):
                    row["total_tokens"] = int(row["total_tokens"])
                charge.add(row["began"], row, row["at"], now)
                counter.recent -= charge.tokens
        counter.as_of = now

    def time_border(self, now, spans, *, capped=False):
        # The cutoff precedes deduplication in capped ledgers: an older duplicate
        # aging out can expose its successor, including one with an earlier timestamp.
        table = "events" if capped else self.table
        future = self.db.execute(f"SELECT min(at) FROM {table} WHERE at>?", (now,)).fetchone()[0]
        self.future = math.inf if future is None else future
        borders = [self.future]
        for seconds in spans:
            first = self.db.execute(f"SELECT min(at) FROM {table} WHERE at>=?", (now - seconds,)).fetchone()[0]
            if first is not None:
                end = first + seconds
                # Samples include the exact hour boundary. Recent tokens do not.
                borders.append(end if not capped and seconds == 3600 and end > now else math.nextafter(end, math.inf))
        return min(borders)

    def timeline(self, now, *, since, worker_turns=False, after=0, opened_since=None):
        columns = "at,began,ord,pos,plane,status,error_code,server_notice,probe,usage_known,estimated_tokens,total_tokens,model"
        plane = ""
        order = "at,ord,pos"
        args = [since, now, after]
        if worker_turns:
            plane = " AND plane IN (" + ",".join("?" for _ in dot_limits.WORKER_PLANES) + ")"
            args.extend(dot_limits.WORKER_PLANES)
            order = "began,at,ord,pos"
        index_hint = f"INDEXED BY {self.table}_seq" if after else ""
        if opened_since is not None:
            plane += " AND began>=?"
            args.append(opened_since)
            index_hint = f"INDEXED BY {self.table}_open"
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
        # A completion refresh has no requested model. The equality predicate below
        # can only return samples for a named model.
        if model is None:
            return []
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
