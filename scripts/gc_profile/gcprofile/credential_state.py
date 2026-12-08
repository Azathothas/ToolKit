"""Login and refresh orchestration over the journal binding and envelope store.

The order is the one the reviewed fixture proves:

1. read the binding record;
2. seal and stage the credential envelope under a fresh generation;
3. publish the record with a compare-and-publish on the revision it observed.

A refresh marks the record `refreshing` before the token exchange, so a lost
response or a failing identity check leaves a quarantine marker. Only a later
`publish_refresh`, or a new verified bind, can leave that state; a second
refresh refuses in the meantime. Every journal operation runs in this process
under the journal lease, exactly like the profile commands.

What this does not do: choose a provider, fetch the JWKS, or hold a browser.
`oauth_wire.LoginVerifier` produces the `VerifiedLogin` this module binds, and
the caller supplies the wire used for refresh.
"""

from dataclasses import dataclass, field
import time
from uuid import uuid4

from . import oauth_wire
from .credentials import CredentialContext, CredentialFailure, RefreshCredential, seal_refresh
from .envelopes import EnvelopeFailure, ProfileEnvelopes
from .oidc import ISSUER
from .profiles import StateConflict
from .refresh import RefreshAttempt, RefreshVerifier
from .rest_reads import ReadAuthorization, Reader
from .winimage import run_profile_registry


class CredentialStateFailure(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class ReadPermit:
    profile: str
    revision: int
    generation: str
    expires_monotonic: float
    grant_not_after: int | None
    _authorization: ReadAuthorization = field(repr=False)


class CredentialState:
    def __init__(self, root, *, clock=time.monotonic, wall=time.time):
        self._root = root
        self._clock = clock
        self._wall = wall

    def _read(self, name):
        return run_profile_registry(self._root, lambda registry: registry.binding(name))

    def _envelopes(self, name):
        profile = run_profile_registry(self._root, lambda registry: registry.resolve(name))
        return profile, ProfileEnvelopes(self._root, profile)

    @staticmethod
    def _context(record, instance_id, generation, subject=None):
        return CredentialContext(instance_id, generation, ISSUER,
                                 record['subject'] if subject is None else subject,
                                 record['client'], record['adapter'], record['project'])

    def _admit_time(self, deadline, grant_not_after=None):
        now = self._clock()
        wall = self._wall() if grant_not_after is not None else 0
        if (not 0 <= now < deadline < 10 ** 12
                or grant_not_after is not None and not 0 <= wall < grant_not_after):
            raise CredentialStateFailure('credential_expired', 'The credential deadline had passed.')

    def _cutoff(self, login, verified_started_utc):
        if (type(login) is not oauth_wire.VerifiedLogin
                or login.identity.issuer != ISSUER
                or not oauth_wire._bearer(login.access_token)):
            raise CredentialStateFailure('credential_identity_invalid',
                                         'Expected one verified Google login.')
        expires = login.refresh_expires_in
        if (type(verified_started_utc) is not int or not 0 < verified_started_utc <= self._wall()
                or expires is not None and (type(expires) is not int
                                            or not 0 < expires < 10 ** 12 - verified_started_utc)):
            raise CredentialStateFailure('credential_expired',
                                         'The verified login start time or refresh lifetime is invalid.')
        not_after = None if expires is None else verified_started_utc + expires
        cutoff = login.identity.expires_at if not_after is None else min(login.identity.expires_at, not_after)
        return not_after, cutoff

    def _stage(self, envelopes, generation, blob):
        try:
            envelopes.stage(generation, blob)
        except EnvelopeFailure as failure:
            raise CredentialStateFailure('credential_store_unavailable',
                                         f'The credential envelope could not be staged: {failure.code}.')

    def bind(self, name, login, *, client, adapter, project, verified_started_utc, client_secret=None):
        """Seal one refresh credential, then publish the record that names it."""
        not_after, cutoff = self._cutoff(login, verified_started_utc)
        if login.identity.client_id != client:
            raise CredentialStateFailure('credential_identity_invalid',
                                         'The login was issued to a different OAuth client.')
        record = self._read(name)
        subject = login.identity.subject
        if record['subject'] is not None and record['subject'] != subject:
            raise CredentialStateFailure('credential_subject_mismatch',
                                         'A different subject is already bound to this profile.')
        if not 0 <= self._clock() < login.access_expires_monotonic or not 0 <= self._wall() < cutoff:
            raise CredentialStateFailure('credential_expired', 'The verified login had already expired.')
        profile, envelopes = self._envelopes(name)
        generation = str(uuid4())
        try:
            context = CredentialContext(profile.instance_id, generation, ISSUER, subject, client, adapter, project)
            sealed = seal_refresh(context, RefreshCredential(login.refresh_token, login.scopes,
                                                             not_after, client_secret))
        except CredentialFailure:
            raise CredentialStateFailure('credential_identity_invalid',
                                         'The login did not carry a usable refresh credential.') from None
        self._stage(envelopes, generation, sealed.blob)
        record = self._publish(lambda registry: registry.bind(
            name, client=client, adapter=adapter, project=project, subject=subject,
            generation=generation, digest=sealed.sha256, expected_revision=record['revision']))
        return record

    def refresh(self, name, wire):
        """Mark, exchange once, verify the same subject, then publish the outcome."""
        record = self._read(name)
        if record['state'] != 'ready':
            raise CredentialStateFailure('credential_not_ready',
                                         'The profile has no usable credential generation.')
        profile, envelopes = self._envelopes(name)
        try:
            context = self._context(record, profile.instance_id, record['generation'])
        except CredentialFailure:
            raise CredentialStateFailure('credential_not_ready',
                                         'The recorded credential binding is incomplete.') from None
        try:
            with envelopes.lease(record['generation']) as blob:
                attempt = RefreshAttempt(context, blob, expected_sha256=record['digest'])
        except EnvelopeFailure as failure:
            raise CredentialStateFailure('credential_store_unavailable',
                                         f'The credential envelope could not be read: {failure.code}.') from None
        except CredentialFailure:
            raise CredentialStateFailure('credential_store_unavailable',
                                         'The sealed credential did not open.') from None
        admission = _Admission(self, name, record)
        staged = RefreshVerifier(wire, wall=self._wall, clock=self._clock).verify(attempt, admission=admission)
        if staged.context != context or staged.source_sha256 != record['digest'] or admission.revision is None:
            raise CredentialStateFailure('credential_binding_changed',
                                         'The credential binding changed during the refresh.')
        generation, digest = record['generation'], record['digest']
        if staged.requires_publish:
            generation = str(uuid4())
            sealed = seal_refresh(self._context(record, profile.instance_id, generation), staged._refresh)
            self._stage(envelopes, generation, sealed.blob)
            digest = sealed.sha256
        published = self._publish(lambda registry: registry.publish_refresh(
            name, expected_revision=admission.revision, generation=generation, digest=digest,
            subject=context.subject))
        return ReadPermit(published['profile'], published['revision'], generation,
                          staged.access_expires_monotonic, staged._refresh.refresh_not_after_utc,
                          ReadAuthorization(staged._access_token, staged._refresh.scopes,
                                            context.quota_project))

    def _publish(self, operation):
        try:
            return run_profile_registry(self._root, operation)
        except StateConflict as conflict:
            raise CredentialStateFailure('credential_binding_changed', str(conflict)) from None

    def _admit(self, name, expected_revision, deadline):
        marker = self._publish(lambda registry: registry.mark_refreshing(
            name, expected_revision=expected_revision))
        self._admit_time(deadline)
        return marker

    def status(self, name):
        """Return the local binding record without the subject or a live check."""
        record = self._read(name)
        record.pop('subject', None)
        return record

    def logout(self, name):
        record = self._read(name)
        if record['state'] not in ('ready', 'refreshing'):
            raise CredentialStateFailure('credential_not_ready',
                                         'The profile has no recorded credential to log out.')
        return self._publish(lambda registry: registry.logout(name, expected_revision=record['revision']))

    def reader(self, permit, transport, *, sleep=time.sleep):
        if type(permit) is not ReadPermit:
            raise CredentialStateFailure('credential_binding_changed',
                                         'Expected a permit issued by this state instance.')
        return Reader(permit._authorization, _Handoff(self, permit, transport),
                      clock=self._clock, wall=self._wall, sleep=sleep)


class _Admission:
    def __init__(self, state, name, record):
        self._state = state
        self._name = name
        self._record = record
        self.revision = None

    def before_exchange(self, deadline, grant_not_after):
        marker = self._state._admit(self._name, self._record['revision'], deadline)
        self.revision = marker['revision']
        self._state._admit_time(deadline, grant_not_after)

    def before_userinfo(self, deadline, grant_not_after):
        latest = self._state._read(self._name)
        if latest['revision'] != self.revision or latest['state'] != 'refreshing':
            raise CredentialStateFailure('credential_binding_changed',
                                         'The refresh marker changed before dispatch.')
        self._state._admit_time(deadline, grant_not_after)


class _Handoff:
    def __init__(self, state, permit, transport):
        self._state = state
        self._permit = permit
        self._transport = transport

    def get(self, path, headers, deadline):
        latest = self._state._read(self._permit.profile)
        if latest['revision'] != self._permit.revision or latest['state'] != 'ready':
            raise CredentialStateFailure('credential_binding_changed',
                                         'The credential binding changed before dispatch.')
        cutoff = min(deadline, self._permit.expires_monotonic)
        self._state._admit_time(cutoff, self._permit.grant_not_after)
        response = self._transport.get(path, headers, cutoff)
        self._state._admit_time(self._permit.expires_monotonic, self._permit.grant_not_after)
        return response
