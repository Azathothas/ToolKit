from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sqlite3
from uuid import UUID, uuid4

from .metadata import decode_projection, load_projection, safe_alias


APPLICATION_ID = int.from_bytes(b'GCPF')
SCHEMA_VERSION = 3
SHA256 = re.compile(r'[0-9a-f]{64}', re.ASCII)
_MEMBER = re.compile(r'[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+', re.ASCII)
STATES = ('pending', 'complete')
SCHEMA = {
    'gc_profiles': '''CREATE TABLE gc_profiles (
        name TEXT PRIMARY KEY NOT NULL,
        instance_id TEXT UNIQUE NOT NULL,
        ag_metadata TEXT
    ) STRICT''',
    'gc_aliases': '''CREATE TABLE gc_aliases (
        alias TEXT PRIMARY KEY NOT NULL,
        profile_name TEXT NOT NULL REFERENCES gc_profiles(name)
    ) STRICT''',
    'gc_setup': '''CREATE TABLE gc_setup (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        archive_sha256 TEXT NOT NULL,
        manifest_sha256 TEXT NOT NULL,
        profile_name TEXT NOT NULL REFERENCES gc_profiles(name),
        interpreter TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('pending', 'complete')),
        default_alias TEXT NOT NULL REFERENCES gc_aliases(alias)
    ) STRICT''',
    'gc_binding': '''CREATE TABLE gc_binding (
        profile TEXT PRIMARY KEY NOT NULL REFERENCES gc_profiles(name),
        client TEXT NOT NULL,
        adapter TEXT NOT NULL,
        project TEXT,
        revision INTEGER NOT NULL CHECK (revision >= 0),
        state TEXT NOT NULL CHECK (state IN ('unbound', 'ready', 'refreshing', 'logged_out')),
        subject TEXT,
        generation TEXT,
        digest TEXT
    ) STRICT''',
}


class StateSchemaError(Exception):
    pass


class StateConflict(Exception):
    pass


@dataclass(frozen=True)
class Profile:
    name: str
    instance_id: str


@dataclass(frozen=True)
class SetupReceipt:
    archive_sha256: str
    manifest_sha256: str
    profile_name: str
    interpreter: str
    state: str
    default_alias: str


def _interpreter(value):
    if type(value) is not str or len(value) > 260 or _MEMBER.fullmatch(value) is None:
        raise ValueError('Expected a bundle-relative interpreter member path.')
    parts = value.split('/')
    if any(part in ('.', '..') for part in parts) or not value.endswith('.exe'):
        raise ValueError('Expected a bundle-relative interpreter member path.')
    return value


class Registry:
    def __init__(self, connection: sqlite3.Connection):
        self._conn = connection
        if connection.in_transaction:
            raise StateSchemaError('A standalone connection is required for profile state.')
        connection.execute('PRAGMA foreign_keys = ON')
        if connection.execute('PRAGMA foreign_keys').fetchone() != (1,):
            raise StateSchemaError('SQLite foreign-key checking is unavailable.')

    @contextmanager
    def _transaction(self, *, write: bool):
        if self._conn.in_transaction:
            raise StateSchemaError('Unexpected open profile transaction.')
        self._conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        try:
            yield
            self._conn.execute('COMMIT')
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute('ROLLBACK')
            raise

    def _properties(self):
        app_id = self._conn.execute('PRAGMA application_id').fetchone()[0]
        version = self._conn.execute('PRAGMA user_version').fetchone()[0]
        objects = dict(self._conn.execute('SELECT name, sql FROM sqlite_schema WHERE sql IS NOT NULL'))
        return app_id, version, objects

    def _setup(self):
        if self._properties() != (APPLICATION_ID, SCHEMA_VERSION, SCHEMA):
            raise StateSchemaError('Missing, foreign, or unsupported profile schema.')
        if self._conn.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise StateSchemaError('Profile state failed SQLite integrity checking.')
        if self._conn.execute('PRAGMA foreign_key_check').fetchone() is not None:
            raise StateSchemaError('Profile state has an invalid reference.')
        row = self._conn.execute('''SELECT archive_sha256, manifest_sha256, profile_name, interpreter, state,
            default_alias FROM gc_setup WHERE singleton = 1''').fetchone()
        if row is None or not all(SHA256.fullmatch(value) for value in row[:2]):
            raise StateSchemaError('Profile setup receipt is missing or invalid.')
        receipt = SetupReceipt(*row)
        profiles = dict(self._conn.execute('SELECT name, instance_id FROM gc_profiles'))
        aliases = dict(self._conn.execute('SELECT alias, profile_name FROM gc_aliases'))
        if (receipt.default_alias not in profiles or receipt.profile_name not in profiles
                or any(aliases.get(name) != name for name in profiles)):
            raise StateSchemaError('Profile state is missing a canonical claim.')
        if receipt.state not in STATES:
            raise StateSchemaError('Profile setup receipt has an invalid state.')
        try:
            _interpreter(receipt.interpreter)
        except ValueError:
            raise StateSchemaError('Profile setup receipt names an invalid interpreter.') from None
        try:
            for alias in aliases:
                safe_alias(alias)
            for value in profiles.values():
                instance = UUID(value)
                if instance.version != 4 or str(instance) != value:
                    raise ValueError
        except ValueError:
            raise StateSchemaError('Profile state contains an invalid local identifier.') from None
        return receipt

    def _lookup(self, alias: str):
        return self._conn.execute('''SELECT p.name, p.instance_id, p.ag_metadata
            FROM gc_profiles p JOIN gc_aliases a ON p.name = a.profile_name WHERE a.alias = ?''',
                                  (alias,)).fetchone()

    def _create(self, name: str):
        self._conn.execute('INSERT INTO gc_profiles (name, instance_id) VALUES (?, ?)', (name, str(uuid4())))
        self._conn.execute('INSERT INTO gc_aliases (alias, profile_name) VALUES (?, ?)', (name, name))

    def initialize(self, archive_sha256: str, *, manifest_sha256: str, interpreter: str) -> bool:
        if not isinstance(archive_sha256, str) or not SHA256.fullmatch(archive_sha256):
            raise ValueError('Expected the SHA-256 digest of a verified archive.')
        if not isinstance(manifest_sha256, str) or not SHA256.fullmatch(manifest_sha256):
            raise ValueError('Expected the SHA-256 digest of the verified manifest.')
        _interpreter(interpreter)
        with self._transaction(write=True):
            if self._properties() != (0, 0, {}):
                existing = self._setup()
                if (existing.archive_sha256, existing.manifest_sha256, existing.interpreter) != (
                        archive_sha256, manifest_sha256, interpreter):
                    raise StateConflict('Setup cannot replace the existing bundle.')
                return False
            for sql in SCHEMA.values():
                self._conn.execute(sql)
            self._conn.execute(f'PRAGMA application_id = {APPLICATION_ID}')
            self._conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
            self._create('acct1-pro')
            self._conn.execute('INSERT INTO gc_setup VALUES (1, ?, ?, ?, ?, ?, ?)',
                               (archive_sha256, manifest_sha256, 'acct1-pro', interpreter, 'pending', 'acct1-pro'))
            return True

    def complete_setup(self) -> bool:
        with self._transaction(write=True):
            receipt = self._setup()
            if receipt.state == 'complete':
                return False
            self._conn.execute("UPDATE gc_setup SET state = 'complete' WHERE singleton = 1")
            return True

    def setup_receipt(self) -> dict:
        with self._transaction(write=False):
            receipt = self._setup()
            instance = self._conn.execute('SELECT instance_id FROM gc_profiles WHERE name = ?',
                                          (receipt.profile_name,)).fetchone()
            return {'archive_sha256': receipt.archive_sha256, 'manifest_sha256': receipt.manifest_sha256,
                    'profile_name': receipt.profile_name, 'profile_instance_id': instance[0],
                    'interpreter': receipt.interpreter, 'state': receipt.state,
                    'default_alias': receipt.default_alias}

    def add(self, name: str) -> bool:
        safe_alias(name)
        with self._transaction(write=True):
            self._setup()
            current = self._lookup(name)
            if current is not None:
                if current[0] != name:
                    raise StateConflict('That alias is already claimed.')
                return False
            self._create(name)
            return True

    def import_metadata(self, alias: str, source: Path) -> bool:
        return self._import_projection(alias, load_projection(alias, source))

    def import_projection(self, alias: str, raw: bytes) -> bool:
        return self._import_projection(alias, decode_projection(alias, raw))

    def _import_projection(self, alias, projection):
        encoded = json.dumps({'name': projection.name, 'aliases': projection.aliases,
                              'email_hint': projection.email_hint}, ensure_ascii=False,
                             separators=(',', ':'))
        with self._transaction(write=True):
            self._setup()
            current = self._lookup(alias)
            if current is None:
                self._create(alias)
                canonical = alias
            else:
                canonical, _, existing = current
                if existing is not None:
                    if existing != encoded:
                        raise StateConflict('The selected profile already has different imported metadata.')
                    return False
            for name in (projection.name, *projection.aliases):
                owner = self._lookup(name)
                if owner is not None:
                    if owner[0] != canonical:
                        raise StateConflict('An imported alias belongs to another profile.')
                    continue
                self._conn.execute('INSERT INTO gc_aliases VALUES (?, ?)', (name, canonical))
            self._conn.execute('UPDATE gc_profiles SET ag_metadata = ? WHERE name = ?', (encoded, canonical))
            return True

    def use(self, alias: str) -> bool:
        safe_alias(alias)
        with self._transaction(write=True):
            current = self._setup().default_alias
            profile = self._lookup(alias)
            if profile is None:
                raise StateConflict('Unknown local profile.')
            canonical = profile[0]
            if canonical == current:
                return False
            self._conn.execute('UPDATE gc_setup SET default_alias = ? WHERE singleton = 1', (canonical,))
            return True

    def resolve(self, alias: str | None = None) -> Profile:
        if alias is not None:
            safe_alias(alias)
        with self._transaction(write=False):
            default = self._setup().default_alias
            current = self._lookup(default if alias is None else alias)
            if current is None:
                raise StateConflict('Unknown local profile.')
            return Profile(*current[:2])

    def list(self) -> dict:
        with self._transaction(write=False):
            default = self._setup().default_alias
            profiles = {name: [] for name, in self._conn.execute('SELECT name FROM gc_profiles ORDER BY name')}
            aliases = self._conn.execute('SELECT alias, profile_name FROM gc_aliases ORDER BY alias')
            for alias, name in aliases:
                if alias != name:
                    profiles[name].append(alias)
            return {'default': default,
                    'profiles': [{'name': name, 'aliases': names} for name, names in profiles.items()]}

    # The binding record is the journal half of the credential store: it names
    # one credential generation and its digest for a profile, never the secret.
    # Every change is a revision-checked transition, so two processes cannot
    # both publish from the same observation.

    _BINDING_STATES = ('unbound', 'ready', 'refreshing', 'logged_out')
    _BINDING_TRANSITIONS = frozenset((
        ('unbound', 'ready', 'bind'), ('ready', 'ready', 'bind'), ('logged_out', 'ready', 'bind'),
        ('refreshing', 'ready', 'bind'),
        ('ready', 'refreshing', 'mark'), ('refreshing', 'ready', 'publish'),
        ('ready', 'logged_out', 'logout'), ('refreshing', 'logged_out', 'logout')))

    def _canonical(self, name):
        default = self._setup().default_alias
        if name is None:
            return default
        safe_alias(name)
        found = self._lookup(name)
        if found is None:
            raise StateConflict('Unknown local profile.')
        return found[0]

    def _binding(self, profile):
        row = self._conn.execute(
            'SELECT client, adapter, project, revision, state, subject, generation, digest '
            'FROM gc_binding WHERE profile = ?', (profile,)).fetchone()
        if row is None:
            return {'profile': profile, 'client': None, 'adapter': None, 'project': None,
                    'revision': 0, 'state': 'unbound', 'subject': None, 'generation': None, 'digest': None}
        client, adapter, project, revision, state, subject, generation, digest = row
        return {'profile': profile, 'client': client, 'adapter': adapter, 'project': project,
                'revision': revision, 'state': state, 'subject': subject,
                'generation': generation, 'digest': digest}

    @staticmethod
    def _binding_shapes(client, adapter, project, subject, generation, digest):
        if type(client) is not str or not 0 < len(client) <= 256:
            raise ValueError('Expected an OAuth client identifier.')
        if type(adapter) is not str or SHA256.fullmatch(adapter) is None:
            raise ValueError('Expected the SHA-256 of the read adapter.')
        if project is not None and (type(project) is not str or not 0 < len(project) <= 128):
            raise ValueError('Expected a quota project identifier or none.')
        if subject is not None and (type(subject) is not str or not 0 < len(subject) <= 255):
            raise ValueError('Expected a verified subject or none.')
        if generation is None:
            if digest is not None:
                raise ValueError('A digest requires a credential generation.')
        else:
            try:
                parsed = UUID(generation)
            except (TypeError, ValueError, AttributeError):
                raise ValueError('Expected a canonical credential generation.') from None
            if type(generation) is not str or parsed.version != 4 or str(parsed) != generation:
                raise ValueError('Expected a canonical credential generation.')
            if type(digest) is not str or SHA256.fullmatch(digest) is None:
                raise ValueError('Expected the SHA-256 of the sealed credential.')

    def _advance(self, profile, expected_revision, state, verb, *, authority=None, subject=None,
                 generation=None, digest=None):
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError('Expected a recorded binding revision.')
        if state not in self._BINDING_STATES:
            raise ValueError('Unknown credential binding state.')
        if verb == 'bind' and (generation is None or digest is None):
            raise ValueError('A bind requires a credential generation and its digest.')
        current = self._binding(profile)
        if current['revision'] != expected_revision:
            raise StateConflict('The credential binding changed before publication.')
        if (current['state'], state, verb) not in self._BINDING_TRANSITIONS:
            raise StateConflict('That credential state change is not allowed.')
        effective = authority if authority is not None else (
            current['client'], current['adapter'], current['project'])
        self._binding_shapes(*effective, subject, generation, digest)
        if authority is not None and current['state'] != 'unbound' and authority != (
                current['client'], current['adapter'], current['project']):
            raise StateConflict('The credential authority does not match the recorded profile.')
        if current['subject'] is not None and subject is not None and current['subject'] != subject:
            raise StateConflict('A different subject is already bound to this profile.')
        if current['subject'] is not None and subject is None and state == 'ready':
            raise StateConflict('The bound subject is sticky and must be supplied again.')
        client, adapter, project = effective
        if current['state'] == 'unbound':
            self._conn.execute('INSERT INTO gc_binding VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?)',
                               (profile, client, adapter, project, state, subject, generation, digest))
        else:
            kept = current['subject'] if subject is None else subject
            self._conn.execute('UPDATE gc_binding SET revision = revision + 1, state = ?, subject = ?, '
                               'generation = ?, digest = ? WHERE profile = ?',
                               (state, kept, generation, digest, profile))
        return self._binding(profile)

    def binding(self, name=None):
        """Return the recorded credential binding. The subject stays local to the caller."""
        with self._transaction(write=False):
            return self._binding(self._canonical(name))

    def bind(self, name, *, client, adapter, project, subject, generation, digest, expected_revision):
        if subject is None:
            raise ValueError('A first bind requires a verified subject.')
        with self._transaction(write=True):
            profile = self._canonical(name)
            return self._advance(profile, expected_revision, 'ready', 'bind',
                                 authority=(client, adapter, project), subject=subject,
                                 generation=generation, digest=digest)

    def mark_refreshing(self, name, *, expected_revision):
        with self._transaction(write=True):
            profile = self._canonical(name)
            current = self._binding(profile)
            return self._advance(profile, expected_revision, 'refreshing', 'mark',
                                 subject=current['subject'], generation=current['generation'],
                                 digest=current['digest'])

    def publish_refresh(self, name, *, expected_revision, generation, digest, subject):
        with self._transaction(write=True):
            profile = self._canonical(name)
            return self._advance(profile, expected_revision, 'ready', 'publish',
                                 subject=subject, generation=generation, digest=digest)

    def logout(self, name, *, expected_revision):
        with self._transaction(write=True):
            profile = self._canonical(name)
            current = self._binding(profile)
            return self._advance(profile, expected_revision, 'logged_out', 'logout',
                                 subject=current['subject'], generation=None, digest=None)
