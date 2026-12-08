"""SQLite lifetime journal for the in-process fake, not a production adapter."""
from contextlib import contextmanager
from dataclasses import astuple, dataclass, field, replace
from hashlib import sha256
import json
import math
import sqlite3
import time
from uuid import uuid4

from .fake_jobs import Attempt, AttemptBinding, JobResult, Session, result_ref, valid_digest, validate_workload
from .fake_provider import (
    CPU_SPECS, HANDLE, INCARNATION, MAX_GENERATION, Credential, FakeProvider,
    JobObservation, Observation, ProviderRefusal, ReadFault, Receipt, ResponseLost, Runtime,
    RuntimeSpec, canonical_uuid4, valid_clock_value, validate_runtime_spec,
)
from .metadata import safe_alias


APPLICATION_ID = int.from_bytes(b'GCLF', 'big')
SCHEMA_VERSION = 3
MAX_BUSY_TIMEOUT_MS = 1000
MAX_TIMEOUT_SECONDS = 60
TERMINAL_PHASES = frozenset({'ready', 'stopped', 'refused'})
PHASES = "'planned', 'submitting', 'unknown', 'ready', 'stopping', 'stopped', 'refused'"
TERMINAL_ATTEMPTS = frozenset({'finished', 'refused'})
UNFINISHED_ATTEMPTS = "'submitting', 'unknown'"
SCHEMA = {
    'fake_profiles': '''CREATE TABLE fake_profiles (
        profile_instance TEXT PRIMARY KEY NOT NULL,
        authority TEXT NOT NULL,
        fixture_id TEXT NOT NULL,
        journal_stamp TEXT NOT NULL
    ) STRICT''',
    'fake_lifetimes': f'''CREATE TABLE fake_lifetimes (
        lifetime_id TEXT PRIMARY KEY NOT NULL,
        profile_instance TEXT NOT NULL REFERENCES fake_profiles(profile_instance),
        name TEXT NOT NULL,
        runtime_id TEXT UNIQUE NOT NULL,
        shape TEXT NOT NULL CHECK (shape IN ('standard', 'highmem')),
        phase TEXT NOT NULL CHECK (phase IN ({PHASES})),
        is_current INTEGER NOT NULL CHECK (is_current IN (0, 1)),
        incarnation TEXT,
        actual_spec TEXT,
        active_stop_id TEXT,
        CHECK (incarnation IS NULL OR actual_spec IS NOT NULL)
    ) STRICT''',
    'fake_current_label': '''CREATE UNIQUE INDEX fake_current_label
        ON fake_lifetimes (profile_instance, name) WHERE is_current = 1''',
    'fake_operations': f'''CREATE TABLE fake_operations (
        operation_id TEXT PRIMARY KEY NOT NULL,
        lifetime_id TEXT NOT NULL REFERENCES fake_lifetimes(lifetime_id),
        verb TEXT NOT NULL CHECK (verb IN ('start', 'stop')),
        fingerprint TEXT NOT NULL,
        request_key TEXT UNIQUE NOT NULL,
        phase TEXT NOT NULL CHECK (phase IN ({PHASES})),
        effect TEXT NOT NULL CHECK (effect IN ('not-dispatched', 'no-effect-proved', 'effect-confirmed', 'unknown')),
        reason TEXT NOT NULL,
        handle TEXT,
        receipt_status TEXT,
        receipt_incarnation TEXT,
        dispatch_generation INTEGER CHECK (dispatch_generation > 0),
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 0)
    ) STRICT''',
    'fake_attempts': f'''CREATE TABLE fake_attempts (
        attempt_id TEXT PRIMARY KEY NOT NULL,
        lifetime_id TEXT NOT NULL REFERENCES fake_lifetimes(lifetime_id),
        fingerprint TEXT NOT NULL,
        runtime_id TEXT NOT NULL,
        incarnation TEXT NOT NULL,
        session_name TEXT NOT NULL,
        session_epoch TEXT NOT NULL,
        deadline REAL NOT NULL,
        timeout REAL NOT NULL CHECK (timeout > 0 AND timeout <= {MAX_TIMEOUT_SECONDS}),
        dispatch_generation INTEGER NOT NULL CHECK (dispatch_generation > 0),
        phase TEXT NOT NULL CHECK (phase IN ({UNFINISHED_ATTEMPTS}, 'finished', 'refused')),
        reason TEXT NOT NULL,
        workload_status TEXT CHECK (workload_status IN ('succeeded', 'failed')),
        output_sha256 TEXT,
        result_ref TEXT,
        CHECK ((phase = 'finished' AND workload_status IS NOT NULL AND output_sha256 IS NOT NULL
            AND result_ref IS NOT NULL) OR (phase != 'finished' AND workload_status IS NULL
            AND output_sha256 IS NULL AND result_ref IS NULL))
    ) STRICT''',
    'fake_open_session_attempt': f'''CREATE UNIQUE INDEX fake_open_session_attempt
        ON fake_attempts (lifetime_id, session_name) WHERE phase IN ({UNFINISHED_ATTEMPTS})''',
}


class LifecycleError(Exception):
    """A stable reason without fixture subject or raw provider diagnostics."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Lifetime:
    lifetime_id: str
    profile_instance: str
    name: str
    runtime_id: str
    shape: str
    phase: str
    is_current: bool
    incarnation: str | None
    actual_spec: RuntimeSpec | None
    active_stop_id: str | None


@dataclass(frozen=True)
class Operation:
    operation_id: str
    lifetime_id: str
    verb: str
    fingerprint: str
    request_key: str
    phase: str
    effect: str
    reason: str
    handle: str | None
    receipt_status: str | None
    receipt_incarnation: str | None
    dispatch_generation: int | None
    created_at: float
    updated_at: float
    _revision: int = field(repr=False)
    runtime_id: str
    profile_instance: str


def _encode(values):
    return json.dumps(values, ensure_ascii=True, separators=(',', ':'))


def _fingerprint(verb, identity, name, lifetime_id, shape=None):
    return sha256(_encode((verb, identity, name, lifetime_id, shape)).encode('ascii')).hexdigest()


def _job_fingerprint(identity, name, lifetime_id, session, workload, timeout):
    intent = ('exec', identity, name, lifetime_id, astuple(session), workload, timeout)
    return sha256(_encode(intent).encode('ascii')).hexdigest()


def _bounded_timeout(timeout):
    if type(timeout) not in (int, float) or not 0 < timeout <= MAX_TIMEOUT_SECONDS:
        raise ValueError('Expected a finite positive timeout up to sixty seconds.')
    return float(timeout)


def _label(name):
    if not isinstance(name, str):
        raise ValueError('Expected a local runtime label.')
    return safe_alias(name)


def _valid_id(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


class Lifecycle:
    """Coordinate one standalone caller-owned connection and one FakeProvider.

    Call initialize() before use. Use a separate connection per competing
    caller, all on the same journal. The fixture tracks the current journal
    stamp, not a file path. This fences stale copies, but a copy of the exact
    current state can take over on its first commit. This is not file identity
    or restart proof. The fault hook receives a checkpoint and its Operation
    or Attempt. It is trusted test code and may interrupt at that checkpoint.
    """

    def __init__(self, connection: sqlite3.Connection, provider: FakeProvider, *,
                 clock=time.monotonic, wall=time.time, sleep=time.sleep, timeout: float = 8,
                 busy_timeout_ms: int = 100, fault=None):
        if not isinstance(connection, sqlite3.Connection) or type(provider) is not FakeProvider:
            raise TypeError('Expected a SQLite connection and the in-process FakeProvider.')
        timeout = _bounded_timeout(timeout)
        if type(busy_timeout_ms) is not int or not 0 <= busy_timeout_ms <= MAX_BUSY_TIMEOUT_MS:
            raise ValueError('SQLite busy timeout is outside the fixture range.')
        self._conn = connection
        self._provider = provider
        self._clock = clock
        self._wall = wall
        self._sleep = sleep
        self._timeout = timeout
        self._busy_ms = busy_timeout_ms
        self._fault = fault
        self._initialized = False

    def _execute(self, sql, params=()):
        cursor = self._conn.cursor()
        cursor.row_factory = None
        try:
            return cursor.execute(sql, params)
        except sqlite3.OperationalError as exc:
            if getattr(exc, 'sqlite_errorcode', 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise LifecycleError('state_busy') from None
            raise LifecycleError('state_io') from None

    @contextmanager
    def _transaction(self, *, write=False):
        if self._conn.in_transaction:
            raise LifecycleError('open_transaction')
        self._execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        try:
            yield
            self._execute('COMMIT')
        except BaseException:
            if self._conn.in_transaction:
                self._execute('ROLLBACK')
            raise

    def _properties(self):
        app_id, = self._execute('PRAGMA main.application_id').fetchone()
        version, = self._execute('PRAGMA main.user_version').fetchone()
        objects = dict(self._execute('SELECT name, sql FROM main.sqlite_schema WHERE sql IS NOT NULL'))
        return app_id, version, objects

    def initialize(self) -> bool:
        """Create or verify the explicit fake schema; return whether created."""
        if self._conn.in_transaction:
            raise LifecycleError('open_transaction')
        self._initialized = False
        if self._execute(f'PRAGMA busy_timeout = {self._busy_ms}').fetchone() != (self._busy_ms,):
            raise LifecycleError('unsupported_sqlite_settings')
        self._execute('PRAGMA foreign_keys = ON')
        self._execute('PRAGMA main.synchronous = FULL')
        journal, = self._execute('PRAGMA main.journal_mode').fetchone()
        database = next(path for _, name, path in self._execute('PRAGMA database_list') if name == 'main')
        if (journal != ('delete' if database else 'memory')
                or self._execute('PRAGMA main.synchronous').fetchone() != (2,)
                or self._execute('PRAGMA foreign_keys').fetchone() != (1,)):
            raise LifecycleError('unsupported_sqlite_settings')
        with self._transaction(write=True):
            properties = self._properties()
            created = properties == (0, 0, {})
            if created:
                for sql in SCHEMA.values():
                    self._execute(sql)
                self._execute(f'PRAGMA main.application_id = {APPLICATION_ID}')
                self._execute(f'PRAGMA main.user_version = {SCHEMA_VERSION}')
            if self._properties() != (APPLICATION_ID, SCHEMA_VERSION, SCHEMA):
                raise LifecycleError('foreign_schema')
            if (self._execute('PRAGMA main.quick_check').fetchall() != [('ok',)]
                    or self._execute('PRAGMA main.foreign_key_check').fetchone() is not None):
                raise LifecycleError('invalid_fake_state')
        self._initialized = True
        return created

    def _verify(self, credential):
        if not self._initialized:
            raise LifecycleError('fake_schema_not_initialized')
        try:
            self._provider.verify(credential)
        except ProviderRefusal as exc:
            raise LifecycleError(exc.code) from None

    def _scope(self, credential, *, require_fixture=False):
        profile = credential.authority.profile_instance
        identity = _encode(astuple(credential.authority))
        row = self._execute('''SELECT authority, fixture_id, journal_stamp FROM main.fake_profiles
            WHERE profile_instance = ?''', (profile,)).fetchone()
        if row is None:
            return profile, identity, None
        if row[0] != identity:
            raise LifecycleError('authority_mismatch')
        if require_fixture and row[1] != self._provider.fixture_id:
            raise LifecycleError('provider_fixture_mismatch')
        return profile, identity, row[2]

    @staticmethod
    def _require_journal(stamp, expected_stamp):
        if stamp != expected_stamp:
            raise LifecycleError('journal_mismatch')

    @contextmanager
    def _journal(self, credential, *, write=False, bind=False):
        """Fence local state changes against handoff; do not call the provider inside."""
        # An issued credential may record results after generation rotation.
        try:
            with self._provider._locked_profile(credential) as gate:
                with self._transaction(write=write):
                    profile, identity, stamp = self._scope(credential, require_fixture=True)
                    self._require_journal(stamp, gate.journal_stamp)
                    if bind and stamp is None:
                        stamp = str(uuid4())
                        self._execute('INSERT INTO main.fake_profiles VALUES (?, ?, ?, ?)',
                                      (profile, identity, self._provider.fixture_id, stamp))
                    before = self._conn.total_changes
                    yield profile, identity
                    if write and stamp == gate.journal_stamp and self._conn.total_changes != before:
                        stamp = str(uuid4())
                        changed = self._execute('''UPDATE main.fake_profiles SET journal_stamp = ?
                            WHERE profile_instance = ?''', (stamp, profile)).rowcount
                        if changed != 1:
                            raise LifecycleError('invalid_fake_state')
                gate.journal_stamp = stamp
        except ProviderRefusal as exc:
            raise LifecycleError(exc.code) from None

    @contextmanager
    def _admission_read(self, credential, expected_stamp):
        """Read the authoritative journal while the provider holds the profile lock."""
        with self._transaction():
            _, _, stamp = self._scope(credential, require_fixture=True)
            self._require_journal(stamp, expected_stamp)
            yield

    def _operation(self, operation_id):
        row = self._execute('''SELECT op.*, life.runtime_id, life.profile_instance
            FROM main.fake_operations op JOIN main.fake_lifetimes life USING (lifetime_id)
            WHERE op.operation_id = ?''', (operation_id,)).fetchone()
        return Operation(*row) if row is not None else None

    def _attempt(self, attempt_id):
        row = self._execute('''SELECT job.*, life.profile_instance FROM main.fake_attempts job
            JOIN main.fake_lifetimes life USING (lifetime_id) WHERE job.attempt_id = ?''', (attempt_id,)).fetchone()
        if row is None:
            return None
        (attempt_id, lifetime_id, fingerprint, runtime_id, incarnation, name, epoch, deadline,
         timeout, generation, phase, reason, status, digest, reference, profile) = row
        session = Session(runtime_id, incarnation, name, epoch)
        binding = AttemptBinding(attempt_id, lifetime_id, fingerprint, session, deadline)
        result = JobResult(status, digest, reference) if status is not None else None
        return Attempt(binding, profile, timeout, generation, phase, reason, result)

    def _has_unfinished_attempt(self, lifetime_id, *, session=None):
        sql = f'''SELECT 1 FROM main.fake_attempts WHERE lifetime_id = ? AND phase IN ({UNFINISHED_ATTEMPTS})'''
        params = (lifetime_id,)
        if session is not None:
            sql += ' AND session_name = ?'
            params += (session,)
        return self._execute(sql + ' LIMIT 1', params).fetchone() is not None

    def _lifetime(self, where, params):
        row = self._execute(f'SELECT * FROM main.fake_lifetimes WHERE {where}', params).fetchone()
        if row is None:
            return None
        lifetime, profile, label, runtime_id, shape, phase, current, incarnation, spec, active_stop = row
        actual = RuntimeSpec(*json.loads(spec)) if spec is not None else None
        return Lifetime(lifetime, profile, label, runtime_id, shape, phase, bool(current), incarnation, actual, active_stop)

    def _current(self, profile, name):
        return self._lifetime('profile_instance = ? AND name = ? AND is_current = 1', (profile, name))

    def _life_by_id(self, lifetime_id):
        return self._lifetime('lifetime_id = ?', (lifetime_id,))

    def _authorized_operation(self, profile, operation_id):
        op = self._operation(operation_id)
        if op is None:
            raise LifecycleError('unknown_operation')
        if op.profile_instance != profile:
            raise LifecycleError('authority_mismatch')
        return op

    def _require_attempt_id_unclaimed(self, profile, attempt_id):
        """An attempt ID stays inside the exec namespace of one profile."""
        operation = self._operation(attempt_id)
        if operation is not None and operation.profile_instance == profile:
            raise LifecycleError('intent_conflict')

    def _require_operation_id_unclaimed(self, profile, operation_id):
        """A start or stop ID stays inside the operation namespace of one profile."""
        attempt = self._attempt(operation_id)
        if attempt is not None and attempt.profile_instance == profile:
            raise LifecycleError('intent_conflict')

    def operation(self, credential: Credential, *, operation_id: str) -> Operation:
        canonical_uuid4(operation_id)
        self._verify(credential)
        with self._transaction():
            profile, _, _ = self._scope(credential)
            return self._authorized_operation(profile, operation_id)

    def lifetime(self, credential: Credential, *, lifetime_id: str) -> Lifetime:
        canonical_uuid4(lifetime_id)
        self._verify(credential)
        with self._transaction():
            profile, _, _ = self._scope(credential)
            life = self._life_by_id(lifetime_id)
            if life is None or life.profile_instance != profile:
                raise LifecycleError('stale_lifetime')
            return life

    def current(self, credential: Credential, *, name: str) -> Lifetime | None:
        """Return the local reservation, not a fresh availability assertion."""
        _label(name)
        self._verify(credential)
        with self._transaction():
            profile, _, _ = self._scope(credential)
            return self._current(profile, name)

    @staticmethod
    def _time(source):
        value = source()
        if not valid_clock_value(value):
            raise LifecycleError('clock_out_of_range')
        return float(value)

    def _deadline(self, timeout=None):
        now = self._time(self._clock)
        deadline = now + (self._timeout if timeout is None else timeout)
        if not math.isfinite(deadline) or deadline <= now:
            raise LifecycleError('clock_out_of_range')
        return deadline

    def _check_deadline(self, deadline):
        if self._time(self._clock) >= deadline:
            raise LifecycleError('read_deadline')

    def _hit(self, checkpoint, op):
        if self._fault is not None:
            self._fault(checkpoint, op)

    def _plan(self, operation_id, lifetime_id, verb, fingerprint):
        now = self._time(self._wall)
        self._execute('''INSERT INTO main.fake_operations
            (operation_id, lifetime_id, verb, fingerprint, request_key, phase, effect, reason, created_at,
             updated_at, revision) VALUES (?, ?, ?, ?, ?, 'planned', 'not-dispatched', 'plan_reserved', ?, ?, 0)''',
                      (operation_id, lifetime_id, verb, fingerprint, operation_id, now, now))
        op = self._operation(operation_id)
        self._hit('before_reservation_commit', op)
        return op

    @staticmethod
    def _replay(existing, profile, fingerprint):
        if existing.profile_instance != profile:
            raise LifecycleError('authority_mismatch')
        if existing.fingerprint != fingerprint:
            raise LifecycleError('intent_conflict')
        return existing

    def start(self, credential: Credential, *, name: str, shape: str, operation_id: str) -> Operation:
        _label(name)
        canonical_uuid4(operation_id)
        if not isinstance(shape, str) or shape not in CPU_SPECS:
            raise ValueError('Expected a supported CPU shape.')
        self._verify(credential)
        with self._journal(credential, write=True, bind=True) as (profile, identity):
            fingerprint = _fingerprint('start', identity, name, operation_id, shape)
            existing = self._operation(operation_id)
            if existing is not None:
                return self._replay(existing, profile, fingerprint)
            self._require_operation_id_unclaimed(profile, operation_id)
            if self._current(profile, name) is not None:
                raise LifecycleError('label_reserved')
            runtime_id = 'runtimes/gc-' + operation_id.replace('-', '')
            self._execute('''INSERT INTO main.fake_lifetimes
                (lifetime_id, profile_instance, name, runtime_id, shape, phase, is_current)
                VALUES (?, ?, ?, ?, ?, 'planned', 1)''', (operation_id, profile, name, runtime_id, shape))
            op = self._plan(operation_id, operation_id, 'start', fingerprint)
        self._hit('after_reservation_commit', op)
        return self._submit(credential, op)

    def stop(self, credential: Credential, *, name: str, lifetime_id: str, operation_id: str) -> Operation:
        _label(name)
        canonical_uuid4(lifetime_id)
        canonical_uuid4(operation_id)
        self._verify(credential)
        with self._journal(credential, write=True) as (profile, identity):
            life = self._current(profile, name)
            if life is not None and life.lifetime_id != lifetime_id:
                raise LifecycleError('stale_lifetime')
            fingerprint = _fingerprint('stop', identity, name, lifetime_id)
            existing = self._operation(operation_id)
            if existing is not None:
                return self._replay(existing, profile, fingerprint)
            self._require_operation_id_unclaimed(profile, operation_id)
            if life is None:
                raise LifecycleError('stale_lifetime')
            if life.phase != 'ready' or life.incarnation is None or life.active_stop_id is not None:
                raise LifecycleError('lifetime_not_ready')
            if self._has_unfinished_attempt(lifetime_id):
                raise LifecycleError('attempt_reserved')
            self._execute('''UPDATE main.fake_lifetimes SET phase = 'stopping', active_stop_id = ?
                WHERE lifetime_id = ?''', (operation_id, lifetime_id))
            op = self._plan(operation_id, lifetime_id, 'stop', fingerprint)
        self._hit('after_reservation_commit', op)
        return self._submit(credential, op)

    def _write_progress(self, op, *, actual_spec=None, verified_incarnation=None, **changes):
        updated = replace(op, **changes)
        if updated == op and actual_spec is None:
            return op
        if op._revision == MAX_GENERATION:
            raise LifecycleError('revision_exhausted')
        updated = replace(updated, updated_at=self._time(self._wall), _revision=op._revision + 1)
        self._execute('''UPDATE main.fake_operations SET phase = ?, effect = ?, reason = ?, handle = ?,
            receipt_status = ?, receipt_incarnation = ?, dispatch_generation = ?, updated_at = ?, revision = ?
            WHERE operation_id = ?''',
                      (updated.phase, updated.effect, updated.reason, updated.handle, updated.receipt_status,
                       updated.receipt_incarnation, updated.dispatch_generation, updated.updated_at,
                       updated._revision, updated.operation_id))
        phase = updated.phase
        if op.verb == 'start':
            where = 'active_stop_id IS NULL'
            params = ()
            active_stop = None
        else:
            where = 'active_stop_id = ?'
            params = (op.operation_id,)
            active_stop = None if phase in TERMINAL_PHASES else op.operation_id
            if phase == 'refused':
                phase = 'ready'
            elif phase == 'submitting':
                phase = 'stopping'
        current = phase not in ('stopped', 'refused')
        if not current and self._has_unfinished_attempt(op.lifetime_id):
            raise LifecycleError('attempt_reserved')
        encoded_spec = _encode(astuple(actual_spec)) if actual_spec is not None else None
        changed = self._execute(f'''UPDATE main.fake_lifetimes SET phase = ?, is_current = ?, active_stop_id = ?,
            actual_spec = coalesce(?, actual_spec), incarnation = coalesce(?, incarnation)
            WHERE lifetime_id = ? AND is_current = 1 AND {where}''',
                                (phase, current, active_stop, encoded_spec, verified_incarnation,
                                 op.lifetime_id, *params)).rowcount
        if changed != 1:
            raise LifecycleError('invalid_fake_state')
        return updated

    def _advance(self, credential, previous, **changes):
        with self._journal(credential, write=True):
            current = self._operation(previous.operation_id)
            if current._revision != previous._revision or current.phase in TERMINAL_PHASES:
                return current, False
            return self._write_progress(current, **changes), True

    def _read(self, deadline, method, *args):
        for attempt in range(3):
            self._check_deadline(deadline)
            try:
                result = method(*args)
            except ProviderRefusal as exc:
                raise LifecycleError(exc.code) from None
            except ReadFault as exc:
                self._check_deadline(deadline)
                if exc.code != 'transient':
                    raise LifecycleError(exc.code) from None
                if attempt == 2:
                    raise LifecycleError('read_unavailable') from None
                delay = exc.retry_after if exc.retry_after is not None else 0.25 * (2 ** attempt)
                if delay >= deadline - self._time(self._clock):
                    raise LifecycleError('read_deadline') from None
                if delay:
                    self._sleep(delay)
            else:
                self._check_deadline(deadline)
                return result

    def _observed_runtime(self, credential, runtime_id, deadline):
        observed = self._read(deadline, self._provider.observe_runtime, credential, runtime_id)
        if (type(observed) is not Observation or observed.authority != credential.authority
                or observed.runtime_id != runtime_id):
            raise LifecycleError('observation_mismatch')
        runtime = observed.runtime
        if runtime is not None:
            if (type(runtime) is not Runtime or runtime.runtime_id != runtime_id
                    or not _valid_id(runtime.incarnation, INCARNATION)):
                raise LifecycleError('observation_mismatch')
            try:
                validate_runtime_spec(runtime.spec)
            except ValueError:
                raise LifecycleError('observation_mismatch') from None
        return runtime

    @staticmethod
    def _target_match(life, runtime):
        if runtime.incarnation != life.incarnation:
            return 'incarnation_mismatch'
        if runtime.spec != CPU_SPECS[life.shape]:
            return 'actual_spec_mismatch'
        return None

    def verified_target(self, credential: Credential, *, name: str, lifetime_id: str) -> Runtime:
        """Return a point-in-time observation, not a dispatch permit."""
        _label(name)
        canonical_uuid4(lifetime_id)
        self._verify(credential)
        with self._transaction():
            profile, _, _ = self._scope(credential, require_fixture=True)
            life = self._current(profile, name)
        if life is None or life.lifetime_id != lifetime_id:
            raise LifecycleError('stale_lifetime')
        if life.phase != 'ready' or life.incarnation is None or life.active_stop_id is not None:
            raise LifecycleError('lifetime_not_ready')
        runtime = self._observed_runtime(credential, life.runtime_id, self._deadline())
        if runtime is None:
            raise LifecycleError('runtime_absent')
        reason = self._target_match(life, runtime)
        if reason is not None:
            raise LifecycleError(reason)
        if self.current(credential, name=name) != life:
            raise LifecycleError('stale_lifetime')
        return runtime

    @staticmethod
    def _ready_job_lifetime(life):
        return (life.phase == 'ready' and life.is_current and life.incarnation is not None
                and life.active_stop_id is None and life.actual_spec == CPU_SPECS[life.shape])

    def _job_lifetime(self, profile, name, lifetime_id):
        life = self._current(profile, name)
        if life is None or life.lifetime_id != lifetime_id:
            raise LifecycleError('stale_lifetime')
        if not self._ready_job_lifetime(life):
            raise LifecycleError('lifetime_not_ready')
        return life

    def _observed_session(self, credential, life, name, deadline):
        observed = self._read(deadline, self._provider.observe_session, credential, life.runtime_id,
                              life.incarnation, name, life.actual_spec)
        if (type(observed) is not Session or (observed.runtime_id, observed.incarnation, observed.name)
                != (life.runtime_id, life.incarnation, name)):
            raise LifecycleError('session_mismatch')
        try:
            canonical_uuid4(observed.epoch)
        except ValueError:
            raise LifecycleError('session_mismatch') from None
        return observed

    def attach(self, credential: Credential, *, name: str, lifetime_id: str, session: str) -> Session:
        """Observe a current, already existing fake session. This is not a lease."""
        _label(name)
        _label(session)
        canonical_uuid4(lifetime_id)
        self._verify(credential)
        deadline = self._deadline()
        with self._journal(credential) as (profile, _):
            life = self._job_lifetime(profile, name, lifetime_id)
        observed = self._observed_session(credential, life, session, deadline)
        with self._journal(credential) as (profile, _):
            if self._job_lifetime(profile, name, lifetime_id) != life:
                raise LifecycleError('stale_lifetime')
        return observed

    def exec(self, credential: Credential, *, name: str, lifetime_id: str, session: str, session_epoch: str,
             attempt_id: str, workload: str, timeout: float | None = None) -> Attempt:
        """Submit one explicit fake job or return the same attempt's recorded status."""
        _label(name)
        _label(session)
        canonical_uuid4(lifetime_id)
        canonical_uuid4(session_epoch)
        canonical_uuid4(attempt_id)
        validate_workload(workload)
        timeout = self._timeout if timeout is None else _bounded_timeout(timeout)
        self._verify(credential)

        def replay(existing, profile, identity):
            if existing.profile_instance != profile:
                raise LifecycleError('authority_mismatch')
            expected = replace(existing.binding.session, name=session, epoch=session_epoch)
            if existing.binding.fingerprint != _job_fingerprint(identity, name, lifetime_id, expected, workload,
                                                                timeout):
                raise LifecycleError('intent_conflict')
            return existing

        with self._journal(credential) as (profile, identity):
            existing = self._attempt(attempt_id)
            if existing is not None:
                return replay(existing, profile, identity)
            self._require_attempt_id_unclaimed(profile, attempt_id)
            life = self._job_lifetime(profile, name, lifetime_id)
            if self._has_unfinished_attempt(lifetime_id, session=session):
                raise LifecycleError('attempt_reserved')
        deadline = self._deadline(timeout)
        target = self._observed_session(credential, life, session, deadline)
        if target.epoch != session_epoch:
            raise LifecycleError('session_mismatch')
        with self._journal(credential, write=True) as (profile, identity):
            existing = self._attempt(attempt_id)
            if existing is not None:
                return replay(existing, profile, identity)
            self._require_attempt_id_unclaimed(profile, attempt_id)
            if self._job_lifetime(profile, name, lifetime_id) != life:
                raise LifecycleError('stale_lifetime')
            if self._has_unfinished_attempt(lifetime_id, session=session):
                raise LifecycleError('attempt_reserved')
            fingerprint = _job_fingerprint(identity, name, lifetime_id, target, workload, timeout)
            self._execute('''INSERT INTO main.fake_attempts
                (attempt_id, lifetime_id, fingerprint, runtime_id, incarnation, session_name, session_epoch,
                 deadline, timeout, dispatch_generation, phase, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'submitting', 'dispatch_marked')''',
                          (attempt_id, lifetime_id, fingerprint, target.runtime_id, target.incarnation, target.name,
                           target.epoch, deadline, timeout, credential.generation))
            attempt = self._attempt(attempt_id)
        return self._submit_attempt(credential, attempt, workload, life.actual_spec)

    def _submit_attempt(self, credential, attempt, workload, spec):
        self._hit('before_attempt_dispatch', attempt)

        def admit(expected_stamp):
            with self._admission_read(credential, expected_stamp):
                current = self._attempt(attempt.attempt_id)
                if (current is None or current.phase in TERMINAL_ATTEMPTS or current.binding != attempt.binding
                        or current.dispatch_generation != credential.generation):
                    return False
                life = self._life_by_id(attempt.lifetime_id)
                session = current.binding.session
                return (life is not None and life.profile_instance == current.profile_instance
                        and self._ready_job_lifetime(life) and life.actual_spec == spec
                        and (life.runtime_id, life.incarnation) == (session.runtime_id, session.incarnation))

        try:
            self._provider.launch_attempt(credential, binding=attempt.binding, workload=workload,
                                          spec=spec, admit=admit, clock=self._clock)
        except ResponseLost:
            return self._settle_attempt(credential, attempt, 'unknown', 'response_lost')
        except ProviderRefusal as exc:
            phase = 'unknown' if exc.code == 'attempt_already_accepted' else 'refused'
            return self._settle_attempt(credential, attempt, phase, exc.code)
        self._hit('after_attempt_response', attempt)
        return self._observe_attempt(credential, attempt, attempt.deadline)

    def _settle_attempt(self, credential, attempt, phase, reason, result=None):
        with self._journal(credential, write=True):
            latest = self._attempt(attempt.attempt_id)
            if latest is None or latest.binding != attempt.binding or latest.profile_instance != attempt.profile_instance:
                raise LifecycleError('invalid_fake_state')
            if latest.phase in TERMINAL_ATTEMPTS or (latest.phase, latest.reason) == (phase, reason):
                return latest
            status, digest, reference = astuple(result) if result is not None else (None, None, None)
            self._execute('''UPDATE main.fake_attempts SET phase = ?, reason = ?, workload_status = ?,
                output_sha256 = ?, result_ref = ? WHERE attempt_id = ?''',
                          (phase, reason, status, digest, reference, attempt.attempt_id))
            return replace(latest, phase=phase, reason=reason, result=result)

    def _observe_attempt(self, credential, attempt, deadline):
        try:
            observed = self._read(deadline, self._provider.observe_attempt, credential, attempt.attempt_id)
        except LifecycleError as exc:
            return self._settle_attempt(credential, attempt, 'unknown', exc.code)
        if observed is None:
            return self._settle_attempt(credential, attempt, 'unknown', 'attempt_unobserved')
        if (type(observed) is not JobObservation or observed.authority != credential.authority
                or observed.binding != attempt.binding or type(observed.generation) is not int
                or observed.generation != attempt.dispatch_generation):
            return self._settle_attempt(credential, attempt, 'unknown', 'attempt_mismatch')
        result = observed.result
        if result is None:
            return self._settle_attempt(credential, attempt, 'unknown', 'attempt_pending')
        if (type(result) is not JobResult or type(result.workload_status) is not str
                or result.workload_status not in ('succeeded', 'failed') or not valid_digest(result.output_sha256)
                or type(result.result_ref) is not str or result.result_ref != result_ref(attempt.attempt_id)):
            return self._settle_attempt(credential, attempt, 'unknown', 'attempt_mismatch')
        try:
            expected = self._provider.expected_attempt_result(credential, attempt.attempt_id)
        except ProviderRefusal as exc:
            return self._settle_attempt(credential, attempt, 'unknown', exc.code)
        if expected != result:
            return self._settle_attempt(credential, attempt, 'unknown', 'attempt_mismatch')
        return self._settle_attempt(credential, attempt, 'finished', 'result_verified', result)

    def reconcile_attempt(self, credential: Credential, *, attempt_id: str) -> Attempt:
        """Record observations of the exact attempt without launching or cancelling work."""
        canonical_uuid4(attempt_id)
        self._verify(credential)
        with self._journal(credential) as (profile, _):
            attempt = self._attempt(attempt_id)
            if attempt is None:
                raise LifecycleError('unknown_attempt')
            if attempt.profile_instance != profile:
                raise LifecycleError('authority_mismatch')
        if attempt.phase in TERMINAL_ATTEMPTS:
            return attempt
        return self._observe_attempt(credential, attempt, self._deadline())

    def _refuse(self, credential, op, reason):
        return self._advance(credential, op, phase='refused', effect='not-dispatched', reason=reason)[0]

    def _uncertain(self, credential, op, reason, **changes):
        return self._advance(credential, op, phase='unknown', reason=reason, **changes)[0]

    def _sender_refused(self, credential, op, reason):
        # A read-only reconciler may already have advanced the dispatch marker.
        with self._journal(credential, write=True):
            latest = self._operation(op.operation_id)
            if latest.phase in TERMINAL_PHASES:
                return latest
            return self._write_progress(latest, phase='refused', effect='not-dispatched', reason=reason)

    def _submit(self, credential, op):
        life = self._life_by_id(op.lifetime_id)
        try:
            deadline = self._deadline()
        except LifecycleError as exc:
            return self._refuse(credential, op, exc.code)
        if op.verb == 'stop':
            try:
                runtime = self._observed_runtime(credential, op.runtime_id, deadline)
            except LifecycleError as exc:
                return self._uncertain(credential, op, exc.code)
            if runtime is None:
                return self._advance(credential, op, phase='stopped', reason='absence_verified')[0]
            reason = self._target_match(life, runtime)
            if reason is not None:
                return self._uncertain(credential, op, reason)
        op, marked = self._advance(credential, op, phase='submitting', effect='unknown', reason='dispatch_marked',
                                   dispatch_generation=credential.generation)
        if not marked:
            return op
        self._hit('before_dispatch', op)
        current = op

        def admit(expected_stamp):
            nonlocal current
            with self._admission_read(credential, expected_stamp):
                current = self._operation(op.operation_id)
                if current is None:
                    raise LifecycleError('invalid_fake_state')
                if current.phase in TERMINAL_PHASES:
                    return False
                target = self._life_by_id(op.lifetime_id)
                expected_stop = op.operation_id if op.verb == 'stop' else None
                if (current.phase not in ('submitting', 'unknown')
                        or current.dispatch_generation != credential.generation
                        or target is None or not target.is_current or target.active_stop_id != expected_stop
                        or target.incarnation != life.incarnation):
                    raise LifecycleError('invalid_fake_state')
            return True

        handoff = dict(request_key=op.request_key, runtime_id=op.runtime_id,
                       admit=admit, deadline=deadline, clock=self._clock)
        try:
            if op.verb == 'start':
                receipt = self._provider.create(credential, spec=CPU_SPECS[life.shape], **handoff)
            else:
                receipt = self._provider.delete(credential, expected_incarnation=life.incarnation, **handoff)
        except ProviderRefusal as exc:
            if current.phase in TERMINAL_PHASES:
                return current
            return self._sender_refused(credential, op, exc.code)
        except ResponseLost:
            return self._uncertain(credential, current, 'response_lost')
        self._hit('after_response_before_receipt', op)
        op = self._record_receipt(credential, op, life, receipt)
        if op.verb == 'start' and op.handle is None:
            return op
        return self._reconcile(credential, op, life, deadline)

    @staticmethod
    def _matches_receipt(credential, op, life, receipt):
        if (type(receipt) is not Receipt or receipt.authority != credential.authority
                or not _valid_id(receipt.handle, HANDLE) or (op.handle is not None and receipt.handle != op.handle)
                or receipt.verb != op.verb or receipt.request_key != op.request_key or receipt.runtime_id != op.runtime_id):
            return False
        if op.verb == 'stop':
            return (receipt.status in ('succeeded', 'failed', 'no-effect', 'precondition-failed')
                    and _valid_id(receipt.incarnation, INCARNATION) and receipt.incarnation == life.incarnation)
        if receipt.status == 'succeeded':
            return _valid_id(receipt.incarnation, INCARNATION)
        return receipt.status in ('pending', 'failed', 'no-effect', 'already-exists') and receipt.incarnation is None

    def _record_receipt(self, credential, op, life, receipt):
        with self._journal(credential, write=True):
            latest = self._operation(op.operation_id)
            if (latest.phase in TERMINAL_PHASES or latest.receipt_status not in (None, 'pending')):
                return latest
            if not self._matches_receipt(credential, latest, life, receipt):
                return self._write_progress(latest, phase='unknown', reason='receipt_mismatch')
            effect = 'no-effect-proved' if receipt.status in ('no-effect', 'precondition-failed') else latest.effect
            return self._write_progress(latest, handle=receipt.handle, receipt_status=receipt.status,
                                        receipt_incarnation=receipt.incarnation, effect=effect)

    def reconcile(self, credential: Credential, *, operation_id: str) -> Operation:
        """Reconcile with provider reads only. Write evidence to the local journal."""
        canonical_uuid4(operation_id)
        self._verify(credential)
        with self._journal(credential) as (profile, _):
            op = self._authorized_operation(profile, operation_id)
            life = self._life_by_id(op.lifetime_id)
        if op.phase in TERMINAL_PHASES:
            return op
        if op.phase == 'planned':
            return self._refuse(credential, op, 'plan_not_dispatched')
        return self._reconcile(credential, op, life, self._deadline())

    def _reconcile(self, credential, op, life, deadline):
        if op.phase in TERMINAL_PHASES:
            return op
        if op.receipt_status == 'pending':
            try:
                receipt = self._read(deadline, self._provider.read_operation, credential, op.handle)
            except LifecycleError as exc:
                return self._uncertain(credential, op, exc.code)
            if receipt is None:
                return self._uncertain(credential, op, 'receipt_unavailable')
            if not self._matches_receipt(credential, op, life, receipt):
                return self._uncertain(credential, op, 'receipt_mismatch')
            op = self._record_receipt(credential, op, life, receipt)
            if op.phase in TERMINAL_PHASES:
                return op
        if op.verb == 'start':
            return self._verify_create(credential, op, life, deadline)
        return self._verify_stop(credential, op, life, deadline)

    def _verify_create(self, credential, op, life, deadline):
        if op.receipt_status == 'no-effect':
            return self._advance(credential, op, phase='refused', effect='no-effect-proved', reason='no_effect_verified')[0]
        if op.receipt_status != 'succeeded':
            reason = {None: 'receipt_unavailable', 'pending': 'create_pending', 'already-exists': 'already_exists',
                      'failed': 'terminal_error_without_proof'}[op.receipt_status]
            return self._uncertain(credential, op, reason)
        try:
            runtime = self._observed_runtime(credential, op.runtime_id, deadline)
        except LifecycleError as exc:
            return self._uncertain(credential, op, exc.code)
        if runtime is None:
            return self._advance(credential, op, phase='stopped', reason='creation_unverified_absence_confirmed')[0]
        if runtime.incarnation != op.receipt_incarnation:
            return self._uncertain(credential, op, 'incarnation_mismatch')
        if runtime.spec != CPU_SPECS[life.shape]:
            return self._uncertain(credential, op, 'actual_spec_mismatch', actual_spec=runtime.spec)
        return self._advance(credential, op, phase='ready', effect='effect-confirmed', reason='creation_verified',
                             actual_spec=runtime.spec, verified_incarnation=runtime.incarnation)[0]

    def _verify_stop(self, credential, op, life, deadline):
        try:
            runtime = self._observed_runtime(credential, op.runtime_id, deadline)
        except LifecycleError as exc:
            return self._uncertain(credential, op, exc.code)
        if runtime is None:
            effect = 'effect-confirmed' if op.receipt_status == 'succeeded' else op.effect
            return self._advance(credential, op, phase='stopped', effect=effect, reason='absence_verified')[0]
        reason = self._target_match(life, runtime)
        if reason is not None:
            return self._uncertain(credential, op, reason)
        if op.effect == 'not-dispatched':
            return self._refuse(credential, op, 'target_verified_no_dispatch')
        if op.receipt_status == 'no-effect':
            return self._advance(credential, op, phase='refused', reason='no_effect_verified')[0]
        if op.receipt_status == 'succeeded':
            return self._advance(credential, op, phase='stopping', reason='absence_not_verified')[0]
        reason = {'precondition-failed': 'incarnation_mismatch', 'failed': 'terminal_error_without_proof',
                  None: 'receipt_unavailable'}[op.receipt_status]
        return self._uncertain(credential, op, reason)
