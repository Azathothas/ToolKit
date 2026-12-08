"""Fixture journal for credential CAS; not a protected state backend or CLI entry point."""

from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
import sqlite3
import time
from typing import Protocol
from uuid import uuid4

from .credentials import (
    CredentialContext, CredentialFailure, RefreshCredential, _SHA256, _SUBJECT, _matches, _uuid4, seal_refresh,
)
from .envelopes import EnvelopeFailure
from .oauth_loopback import _CLIENT_ID
from .oauth_wire import VerifiedLogin, _bearer
from .oidc import GoogleIdentity, ISSUER
from .refresh import RefreshAttempt, RefreshVerifier
from .rest_reads import PROJECT, ReadAuthorization, Reader


_APPLICATION_ID = int.from_bytes(b'GCBF')
_SCHEMA = '''CREATE TABLE fixture_binding (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    profile TEXT NOT NULL,
    client TEXT NOT NULL,
    adapter TEXT NOT NULL,
    project TEXT,
    revision INTEGER NOT NULL CHECK (revision >= 0),
    state TEXT NOT NULL CHECK (state IN ('unbound', 'ready', 'refreshing', 'logged_out')),
    subject TEXT,
    generation TEXT,
    digest TEXT
) STRICT'''
_MESSAGES = {
    'binding_journal_unavailable': 'The fixture binding journal is unavailable or invalid.',
    'binding_identity_mismatch': 'The credential authority does not match the recorded profile.',
    'binding_not_ready': 'The fixture has no usable credential generation.',
    'binding_envelope_unavailable': 'The exact protected envelope could not be staged or opened.',
    'binding_changed': 'The credential binding changed before admission or publication.',
    'binding_expired': 'The credential or dispatch deadline has expired.',
}


class BindingFailure(Exception):
    def __init__(self, code):
        super().__init__(_MESSAGES[code])
        self.code = code


@dataclass(frozen=True)
class BindingObservation:
    state: str
    generation: str | None
    _revision: int = field(repr=False)
    _subject: str | None = field(repr=False)
    _digest: str | None = field(repr=False)
    _owner: object = field(repr=False, compare=False)


@dataclass(frozen=True)
class _ReadPermit:
    binding: BindingObservation
    authorization: ReadAuthorization = field(repr=False)
    expires_monotonic: float
    grant_not_after: int | None


class _FixtureEnvelopeStore(Protocol):
    def stage(self, generation: str, blob: bytes) -> None:
        """Exclusively stage an entry without overwriting a generation."""

    def lease(self, generation: str) -> AbstractContextManager[bytes]:
        """Pin the entry and its exact immutable bytes until exit, without suppressing errors."""


class FixtureBindings:
    """CAS over a trusted synthetic store. An unpinned pathname read is not a lease."""

    def __init__(self, database: Path, envelopes: _FixtureEnvelopeStore, *, profile_instance, client_id,
                 adapter_sha256, quota_project, clock=time.monotonic, wall=time.time):
        if (not _uuid4(profile_instance) or not _matches(_CLIENT_ID, client_id)
                or not _matches(_SHA256, adapter_sha256)
                or quota_project is not None and not _matches(PROJECT, quota_project)):
            raise BindingFailure('binding_identity_mismatch')
        if not callable(getattr(envelopes, 'stage', None)) or not callable(getattr(envelopes, 'lease', None)):
            raise BindingFailure('binding_envelope_unavailable')
        self._authority = profile_instance, client_id, adapter_sha256, quota_project
        self._uri = Path(database).absolute().as_uri()
        self._envelopes = envelopes
        self._clock = clock
        self._wall = wall
        self._owner = object()

    @contextmanager
    def _transaction(self, *, initialize=False):
        uri = self._uri + ('?mode=rwc' if initialize else '?mode=rw')
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=1., isolation_level=None)) as db:
                db.execute('PRAGMA trusted_schema = OFF')
                db.execute('PRAGMA synchronous = FULL')
                if db.execute('PRAGMA synchronous').fetchone() != (2,):
                    raise BindingFailure('binding_journal_unavailable')
                db.execute('BEGIN IMMEDIATE')
                try:
                    if db.execute('PRAGMA journal_mode').fetchone() != ('delete',):
                        raise BindingFailure('binding_journal_unavailable')
                    version = db.execute('PRAGMA user_version').fetchone()[0]
                    app_id = db.execute('PRAGMA application_id').fetchone()[0]
                    objects = db.execute('SELECT name, sql FROM sqlite_schema ORDER BY name').fetchall()
                    if initialize and (app_id, version, objects) == (0, 0, []):
                        db.execute(_SCHEMA)
                        db.execute(f'PRAGMA application_id = {_APPLICATION_ID}')
                        db.execute('PRAGMA user_version = 1')
                        db.execute("INSERT INTO fixture_binding VALUES (1, ?, ?, ?, ?, 0, 'unbound', NULL, NULL, NULL)",
                                   self._authority)
                    elif (app_id, version, objects) != (_APPLICATION_ID, 1, [('fixture_binding', _SCHEMA)]):
                        raise BindingFailure('binding_journal_unavailable')
                    yield db
                    db.execute('COMMIT')
                except BaseException:
                    if db.in_transaction:
                        db.execute('ROLLBACK')
                    raise
        except sqlite3.Error:
            raise BindingFailure('binding_journal_unavailable') from None

    def initialize(self):
        with self._transaction(initialize=True) as db:
            self._observation(db)

    def _context(self, subject, generation):
        profile, client, adapter, project = self._authority
        return CredentialContext(profile, generation, ISSUER, subject, client, adapter, project)

    def _observation(self, db):
        row = db.execute('SELECT profile, client, adapter, project, revision, state, subject, generation, digest '
                         'FROM fixture_binding WHERE singleton = 1').fetchone()
        if row is None:
            raise BindingFailure('binding_journal_unavailable')
        if row[:4] != self._authority:
            raise BindingFailure('binding_identity_mismatch')
        revision, state, subject, generation, digest = row[4:]
        absent = generation is None and digest is None
        try:
            if state == 'unbound' and subject is None and absent and revision == 0:
                pass
            elif (state == 'logged_out' and absent and revision > 0
                  and (subject is None or _matches(_SUBJECT, subject))):
                pass
            elif state in ('ready', 'refreshing') and revision > 0 and _matches(_SHA256, digest):
                self._context(subject, generation)
            else:
                raise BindingFailure('binding_journal_unavailable')
        except CredentialFailure:
            raise BindingFailure('binding_journal_unavailable') from None
        return BindingObservation(state, generation, revision, subject, digest, self._owner)

    def observe(self):
        with self._transaction() as db:
            return self._observation(db)

    def _compare(self, db, expected):
        current = self._observation(db)
        if type(expected) is not BindingObservation or expected._owner is not self._owner or current != expected:
            raise BindingFailure('binding_changed')

    def _write(self, db, prior, state, subject, generation, digest):
        db.execute('UPDATE fixture_binding SET revision = revision + 1, state = ?, subject = ?, generation = ?, '
                   'digest = ? WHERE singleton = 1', (state, subject, generation, digest))
        return replace(prior, state=state, generation=generation, _revision=prior._revision + 1,
                       _subject=subject, _digest=digest)

    def _stage(self, context, value):
        try:
            sealed = seal_refresh(context, value)
            self._envelopes.stage(context.generation, sealed.blob)
        except (CredentialFailure, OSError, KeyError, EnvelopeFailure):
            raise BindingFailure('binding_envelope_unavailable') from None
        return sealed

    @contextmanager
    def _lease(self, generation, *, exact=None):
        try:
            with self._envelopes.lease(generation) as blob:
                if type(blob) is not bytes or (exact is not None and blob != exact):
                    raise BindingFailure('binding_envelope_unavailable')
                yield blob
        except (OSError, KeyError, EnvelopeFailure):
            raise BindingFailure('binding_envelope_unavailable') from None

    def _check_time(self, deadline, grant_not_after=None):
        now = self._clock()
        wall = self._wall() if grant_not_after is not None else 0
        if (not 0 <= now < deadline < 10**12
                or grant_not_after is not None and not 0 <= wall < grant_not_after):
            raise BindingFailure('binding_expired')

    def bind(self, expected, login, *, verified_started_utc, client_secret=None):
        """Trust the fixture's VerifiedLogin and start time; do not attest fresh consent."""
        if (type(login) is not VerifiedLogin or type(login.identity) is not GoogleIdentity
                or login.identity.issuer != ISSUER or login.identity.client_id != self._authority[1]
                or not _bearer(login.access_token)):
            raise BindingFailure('binding_identity_mismatch')
        subject = login.identity.subject
        expires = login.refresh_expires_in
        if (type(verified_started_utc) is not int or not 0 < verified_started_utc <= self._wall()
                or expires is not None and (type(expires) is not int or not 0 < expires < 10**12 - verified_started_utc)):
            raise BindingFailure('binding_expired')
        not_after = None if expires is None else verified_started_utc + expires
        cutoff = login.identity.expires_at if not_after is None else min(login.identity.expires_at, not_after)
        with self._transaction() as db:
            self._compare(db, expected)
            if expected._subject is not None and expected._subject != subject:
                raise BindingFailure('binding_identity_mismatch')
            self._check_time(login.access_expires_monotonic, cutoff)
        try:
            context = self._context(subject, str(uuid4()))
            value = RefreshCredential(login.refresh_token, login.scopes, not_after, client_secret)
        except CredentialFailure:
            raise BindingFailure('binding_identity_mismatch') from None
        sealed = self._stage(context, value)
        with self._lease(context.generation, exact=sealed.blob), self._transaction() as db:
            self._compare(db, expected)
            self._check_time(login.access_expires_monotonic, cutoff)
            return self._write(db, expected, 'ready', subject, context.generation, sealed.sha256)

    def logout(self):
        with self._transaction() as db:
            prior = self._observation(db)
            self._write(db, prior, 'logged_out', prior._subject, None, None)

    def refresh(self, wire):
        initial = self.observe()
        if initial.state != 'ready':
            raise BindingFailure('binding_not_ready')
        context = self._context(initial._subject, initial.generation)
        with self._lease(initial.generation) as blob:
            try:
                attempt = RefreshAttempt(context, blob, expected_sha256=initial._digest)
            except CredentialFailure:
                raise BindingFailure('binding_envelope_unavailable') from None
        gate = _RefreshAdmission(self, initial)
        result = RefreshVerifier(wire, wall=self._wall, clock=self._clock).verify(attempt, admission=gate)
        if result.context != context or result.source_sha256 != initial._digest or gate.admitted is None:
            raise BindingFailure('binding_changed')
        not_after = result._refresh.refresh_not_after_utc
        generation, digest = initial.generation, initial._digest
        if result.requires_publish:
            generation = str(uuid4())
            sealed = self._stage(replace(context, generation=generation), result._refresh)
            blob, digest = sealed.blob, sealed.sha256
        with self._lease(generation, exact=blob), self._transaction() as db:
            self._compare(db, gate.admitted)
            self._check_time(result.access_expires_monotonic, not_after)
            current = self._write(db, gate.admitted, 'ready', context.subject, generation, digest)
        return _ReadPermit(current, ReadAuthorization(result._access_token, result._refresh.scopes,
                                                       context.quota_project), result.access_expires_monotonic, not_after)

    def reader(self, permit, transport, *, sleep=time.sleep):
        if type(permit) is not _ReadPermit or permit.binding._owner is not self._owner:
            raise BindingFailure('binding_changed')
        return Reader(permit.authorization, _ReadHandoff(self, permit, transport),
                      clock=self._clock, wall=self._wall, sleep=sleep)


class _RefreshAdmission:
    def __init__(self, journal, initial):
        self._journal = journal
        self._initial = initial
        self.admitted = None

    def before_exchange(self, deadline, grant_not_after):
        journal = self._journal
        with journal._transaction() as db:
            journal._compare(db, self._initial)
            journal._check_time(deadline, grant_not_after)
            marker = journal._write(db, self._initial, 'refreshing', self._initial._subject,
                                    self._initial.generation, self._initial._digest)
        self.admitted = marker
        # A late commit still leaves a quarantine marker, not permission to retry.
        journal._check_time(deadline, grant_not_after)

    def before_userinfo(self, deadline, grant_not_after):
        journal = self._journal
        with journal._transaction() as db:
            journal._compare(db, self.admitted)
            journal._check_time(deadline, grant_not_after)
        journal._check_time(deadline, grant_not_after)


class _ReadHandoff:
    def __init__(self, journal, permit, transport):
        self._journal = journal
        self._permit = permit
        self._transport = transport

    def get(self, path, headers, deadline):
        journal = self._journal
        permit = self._permit
        deadline = min(deadline, permit.expires_monotonic)
        with journal._transaction() as db:
            journal._compare(db, permit.binding)
            journal._check_time(deadline, permit.grant_not_after)
        journal._check_time(deadline, permit.grant_not_after)
        response = self._transport.get(path, headers, deadline)
        journal._check_time(permit.expires_monotonic, permit.grant_not_after)
        return response
