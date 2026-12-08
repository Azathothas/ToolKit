"""Per-profile credential envelopes in the private profile tree.

This store owns bytes, not authority. A caller publishes the credential
generation and its exact digest in the journal; this module only guarantees
that a named generation is one exclusive private file under the profile's
`config` directory and that its bytes can be pinned for one operation. It never
decides which generation is current, never falls back to another generation and
never reads an ambient location.

An orphan left by a crash between staging and the journal commit is inert: it is
never adopted or pruned. Refusals are `EnvelopeFailure` with a stable `code`; the
binding fixture catches that type explicitly, so a store refusal becomes a
`binding_envelope_unavailable` rather than leaking as a native I/O error.
"""

from contextlib import ExitStack, contextmanager
from uuid import UUID

from .profiles import Profile
from .winlayout import MAX_FILE_BYTES, profile_tree
from .winstate import StateIsolationError


class EnvelopeFailure(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class EnvelopeConflict(EnvelopeFailure):
    def __init__(self):
        super().__init__('envelope_conflict')


class EnvelopeMissing(EnvelopeFailure):
    def __init__(self):
        super().__init__('envelope_missing')


_REASONS = {
    'profile_file_too_large': 'envelope_invalid',
    'profile_file_stream_unexpected': 'envelope_invalid',
    'profile_file_identity_mismatch': 'envelope_invalid',
    'state_hard_link': 'envelope_invalid',
    'state_reparse_point': 'envelope_invalid',
    'state_path_alias': 'envelope_invalid',
    'state_acl_not_private': 'envelope_invalid',
    'invalid_profile_tree_identity': 'envelope_profile_invalid',
}


def _generation(value):
    if type(value) is not str:
        raise EnvelopeFailure('envelope_generation_invalid')
    try:
        parsed = UUID(value)
    except (ValueError, AttributeError):
        raise EnvelopeFailure('envelope_generation_invalid') from None
    if parsed.version != 4 or str(parsed) != value:
        raise EnvelopeFailure('envelope_generation_invalid')
    return value + '.bin'


def _refuse(refusal):
    if refusal.reason == 'profile_file_exists':
        raise EnvelopeConflict() from None
    if refusal.reason == 'profile_file_missing':
        raise EnvelopeMissing() from None
    raise EnvelopeFailure(_REASONS.get(refusal.reason, 'envelope_unavailable')) from None


class ProfileEnvelopes:
    """Exclusive-stage and pinned-lease store inside one published profile tree."""

    def __init__(self, root, profile):
        if type(profile) is not Profile or type(profile.name) is not str or type(profile.instance_id) is not str:
            raise EnvelopeFailure('envelope_profile_invalid')
        self._root = root
        self._profile = profile

    @contextmanager
    def _tree(self):
        with ExitStack() as stack:
            try:
                layout = stack.enter_context(profile_tree(self._root, self._profile, create=False))
            except StateIsolationError as refusal:
                _refuse(refusal)
            yield layout

    def stage(self, generation, blob):
        """Create one generation exclusively. An existing generation is a conflict."""
        leaf = _generation(generation)
        if type(blob) is not bytes or not 0 < len(blob) <= MAX_FILE_BYTES:
            raise EnvelopeFailure('envelope_bytes_invalid')
        try:
            with self._tree() as layout:
                layout.create_file('config', leaf, blob)
        except StateIsolationError as refusal:
            _refuse(refusal)

    @contextmanager
    def lease(self, generation):
        """Pin one generation's exact bytes for the duration of the block."""
        leaf = _generation(generation)
        with ExitStack() as outer:
            try:
                layout = outer.enter_context(self._tree())
                stack = outer.enter_context(ExitStack())
                blob = stack.enter_context(layout.open_file('config', leaf))
            except StateIsolationError as refusal:
                _refuse(refusal)
            yield blob
