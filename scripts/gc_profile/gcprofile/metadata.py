from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat

from .jsonio import decode_object


MAX_PROJECTION = 16_384
ALIAS = re.compile(r'[a-z][a-z0-9-]{0,31}', re.ASCII)
RESERVED = {'con', 'prn', 'aux', 'nul'} | {f'{prefix}{n}' for prefix in ('com', 'lpt') for n in range(1, 10)}
REQUIRED = {'schema_version', 'name', 'aliases'}


def safe_alias(value: str) -> str:
    if not ALIAS.fullmatch(value) or value in RESERVED:
        raise ValueError('Expected a lower-case, non-reserved alias.')
    return value


def local_path(value: str) -> Path:
    path = Path(value)
    if os.name == 'nt':
        isreserved = getattr(os.path, 'isreserved', None)
        reserved = isreserved(value) if isreserved is not None else path.is_reserved()
        if (path.drive and (not re.fullmatch(r'[A-Za-z]:', path.drive) or not path.is_absolute())
                or path.root and not path.drive
                or any(':' in part for part in path.parts[1 if path.anchor else 0:])
                or reserved):
            raise ValueError('Expected a local file path.')
    if not value or '\x00' in value:
        raise ValueError('Expected a local file path.')
    return path


@dataclass(frozen=True)
class Projection:
    name: str
    aliases: tuple[str, ...]
    email_hint: str | None
    fields: tuple[str, ...]


def read_projection(source: Path) -> bytes:
    if not source.is_file():
        raise OSError('Expected a regular projection file.')
    with source.open('rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError('Expected a regular projection file.')
        return stream.read(MAX_PROJECTION + 1)


def decode_projection(alias: str, raw: bytes) -> Projection:
    safe_alias(alias)
    projection = decode_object(raw, MAX_PROJECTION)
    if not REQUIRED <= projection.keys() <= REQUIRED | {'email_hint'}:
        raise ValueError('Unexpected projection fields.')
    if type(projection['schema_version']) is not int or projection['schema_version'] != 1:
        raise ValueError('Unsupported projection version.')
    if not isinstance(projection['name'], str) or not isinstance(projection['aliases'], list):
        raise ValueError('Invalid projection names.')
    names = [projection['name'], *projection['aliases']]
    if not all(isinstance(name, str) and name.isascii() for name in names):
        raise ValueError('Invalid projection names.')
    normalized = [safe_alias(name.lower()) for name in names]
    if len(normalized) != len(set(normalized)) or alias not in normalized:
        raise ValueError('Expected exactly one matching name or alias.')
    hint = projection.get('email_hint')
    if 'email_hint' in projection:
        if (not isinstance(hint, str) or len(hint) > 254
                or not re.fullmatch(r'[^@\s]+@[^@\s]+', hint)
                or not hint.isprintable()):
            raise ValueError('Invalid optional email hint.')
    return Projection(normalized[0], tuple(sorted(normalized[1:])), hint, tuple(sorted(projection)))


def load_projection(alias: str, source: Path) -> Projection:
    safe_alias(alias)
    return decode_projection(alias, read_projection(source))


def preview(alias: str, source: Path) -> dict:
    projection = load_projection(alias, source)
    return {'dry_run': True, 'matched_alias': alias, 'fields': list(projection.fields)}
