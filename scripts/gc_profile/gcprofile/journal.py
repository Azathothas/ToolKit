"""Profile journal access for the CLI.

The journal is our own bounded SQLite image inside the private state root, so a
read runs in this trusted process under the same lease, SQL and deadline limits
as every other journal operation. An image from an untrusted source still goes
through the packaged worker; the CLI never accepts one.

Every refusal carries a stable code and a process exit code so the CLI can map
it without inspecting messages.
"""

from pathlib import Path

from . import winlayout
from .profiles import StateConflict
from .winimage import run_profile_registry
from .winstate import StateIsolationError, default_root


MISSING = frozenset(('state_root_missing', 'profile_state_missing'))


class JournalFailure(Exception):
    def __init__(self, code, exit_code, message):
        self.code = code
        self.exit_code = exit_code
        super().__init__(message)


def state_root(explicit):
    """Return the explicit root or the per-user default, without creating either."""
    if explicit is not None:
        return Path(explicit)
    try:
        return default_root()
    except StateIsolationError as refusal:
        if refusal.reason == 'windows_state_unavailable':
            raise JournalFailure(refusal.reason, 4, 'Persistent state requires native Windows.') from None
        raise JournalFailure(refusal.reason, 9, 'The state root could not be resolved.') from None


def _run(root, operation):
    try:
        return run_profile_registry(root, operation)
    except StateConflict as conflict:
        raise JournalFailure('profile_state_conflict', 5, str(conflict)) from None
    except StateIsolationError as refusal:
        if refusal.reason in MISSING:
            raise JournalFailure('profile_state_missing', 5,
                                 'No managed profile state. Run `gc_profile setup` first.') from None
        if refusal.reason == 'image_missing_database':
            raise JournalFailure('profile_state_incomplete', 5,
                                 'The profile journal has a lock but no image, so a first setup did not finish. '
                                 'Remove the state root to start over.') from None
        if refusal.reason == 'image_invalid_database':
            raise JournalFailure('profile_state_unsupported', 9,
                                 'The profile journal is corrupt or was written by an older build. '
                                 'Remove the state root only if it holds nothing you need, then run '
                                 '`gc_profile setup` again.') from None
        if refusal.reason == 'windows_state_unavailable':
            raise JournalFailure(refusal.reason, 4, 'Persistent state requires native Windows.') from None
        raise JournalFailure(refusal.reason, 9,
                             f'Local profile state was refused: {refusal.reason}.') from None


def _provision(root, alias):
    """Publish the profile tree the journal now claims, or refuse with its reason."""
    profile = _run(root, lambda registry: registry.resolve(alias))
    try:
        with winlayout.profile_tree(root, profile, create=True):
            pass
    except StateIsolationError as refusal:
        raise JournalFailure(refusal.reason, 9,
                             f'The profile tree could not be published: {refusal.reason}.') from None
    return profile


def list_profiles(root):
    return _run(root, lambda registry: registry.list())


def resolve_profile(root, alias=None):
    profile = _run(root, lambda registry: registry.resolve(alias))
    return {'name': profile.name, 'instance_id': profile.instance_id}


def add_profile(root, alias):
    changed = _run(root, lambda registry: registry.add(alias))
    _provision(root, alias)
    return {'alias': alias, 'changed': changed}


def use_profile(root, alias):
    return {'alias': alias, 'changed': _run(root, lambda registry: registry.use(alias))}


def import_projection(root, alias, raw):
    changed = _run(root, lambda registry: registry.import_projection(alias, raw))
    _provision(root, alias)
    return {'alias': alias, 'changed': changed}


def setup_receipt(root):
    return _run(root, lambda registry: registry.setup_receipt())
