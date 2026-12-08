"""Idempotent setup over the journal, the release and the profile tree.

The order here is forced: the profile journal bootstraps only into a root that
contains nothing but its own `registry` child, so the journal is written before
any sibling exists. Each step is independently idempotent, and a repeat setup
re-verifies instead of writing.

Recognized states are `absent`, `pending` and `complete`. A pending receipt
means the claim exists and publication may still be unfinished; the presence of
siblings says how far it got. Anything else is refused, never repaired.

This coordinator does not verify the archive pin, contain the worker, or bind
installed files at use. Those remain separate gates.
"""

from contextlib import ExitStack
from pathlib import Path

from . import winimage, wininstall, winlayout, winstate
from .profiles import Profile
from .winstate import StateIsolationError


_JOURNAL = 'registry'
_RELEASE = 'release'
_PROFILES = 'profiles'
_RECOGNIZED = frozenset((_JOURNAL, _RELEASE, _PROFILES))


def _entries(root):
    if not root.is_dir():
        raise StateIsolationError('setup_root_invalid')
    try:
        return {item.name for item in root.iterdir()}
    except OSError:
        raise StateIsolationError('setup_root_invalid') from None


def _journal_receipt(root):
    return winimage.run_profile_registry(root, lambda registry: registry.setup_receipt())


def _require_pin(receipt, verified):
    for field, value in (('archive_sha256', verified.archive_sha256),
                         ('manifest_sha256', verified.manifest_sha256),
                         ('interpreter', verified.interpreter)):
        if receipt[field] != value:
            raise StateIsolationError('setup_pin_mismatch')


def classify(root, verified):
    """Return `absent`, `pending` or `complete`, or refuse the tree."""
    entries = _entries(root)
    if not entries:
        return 'absent'
    if wininstall.RELEASE_STAGE in entries:
        raise StateIsolationError('setup_stage_orphaned')
    if _JOURNAL not in entries or not entries <= _RECOGNIZED:
        raise StateIsolationError('setup_state_unrecognized')
    receipt = _journal_receipt(root)
    _require_pin(receipt, verified)
    release, profile = _RELEASE in entries, _PROFILES in entries
    if receipt['state'] == 'complete':
        if not (release and profile):
            raise StateIsolationError('setup_receipt_without_tree')
        return 'complete'
    if receipt['state'] == 'pending':
        return 'pending'
    raise StateIsolationError('setup_receipt_invalid')


def _verify_complete(root, verified, receipt):
    with wininstall.release_tree(root, verified, create=False) as lease:
        lease.member_path(verified.interpreter)
    with winlayout.profile_tree(root, Profile(receipt['profile_name'], receipt['profile_instance_id']),
                                create=False):
        pass


def setup(root, verified, *, create=True):
    """Publish or re-verify one setup. Never repairs or adopts partial work."""
    if not hasattr(root, '__fspath__') and not isinstance(root, (str, bytes)):
        raise StateIsolationError('invalid_state_root')
    if type(verified).__name__ != 'VerifiedBundle':
        raise StateIsolationError('setup_bundle_invalid')
    root = Path(root)
    # The inspection lease expects a stock `state.db` root and shares it
    # read-only, so it is used only to create or validate an empty root. Once the
    # journal exists, the journal, release and profile proofs validate themselves.
    if not root.exists() or (root.is_dir() and not any(root.iterdir())):
        with winstate.state_lease(root, create=create):
            pass

    state = classify(root, verified)
    if state == 'complete':
        receipt = _journal_receipt(root)
        _verify_complete(root, verified, receipt)
        return {'state': 'complete', 'changed': False, 'release_created': False,
                'archive_sha256': verified.archive_sha256, 'profile': receipt['profile_name']}

    if state == 'absent':
        changed = winimage.run_profile_registry(
            root,
            lambda registry: registry.initialize(verified.archive_sha256,
                                                 manifest_sha256=verified.manifest_sha256,
                                                 interpreter=verified.interpreter),
            initialize=True)
        if changed is not True:
            raise StateIsolationError('setup_receipt_missing')
    receipt = _journal_receipt(root)
    if receipt['state'] != 'pending':
        raise StateIsolationError('setup_receipt_invalid')

    with wininstall.release_tree(root, verified, create=True) as lease:
        release_created = lease.created
        lease.member_path(verified.interpreter)
    with winlayout.profile_tree(root, Profile(receipt['profile_name'], receipt['profile_instance_id']),
                                create=True):
        pass

    if winimage.run_profile_registry(root, lambda registry: registry.complete_setup()) is not True:
        raise StateIsolationError('setup_receipt_not_pending')
    final = _journal_receipt(root)
    if final['state'] != 'complete':
        raise StateIsolationError('setup_receipt_missing')
    _verify_complete(root, verified, final)
    return {'state': 'complete', 'changed': True, 'release_created': release_created,
            'archive_sha256': verified.archive_sha256, 'profile': final['profile_name']}
