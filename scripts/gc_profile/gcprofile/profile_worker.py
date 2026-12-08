"""One-shot private SQLite-image worker. No filesystem paths in its protocol."""

import json
import sys
from uuid import UUID

from .jsonio import decode_object
from .metadata import MAX_PROJECTION, safe_alias
from .profiles import SHA256, STATES, StateConflict, _interpreter
from .winimage import IMAGE_LIMIT, _operate, _page_size
from .winstate import StateIsolationError


REQUEST_HEADER_LIMIT = 4096
RESPONSE_HEADER_LIMIT = 131072
REQUEST_LIMIT = 4 + REQUEST_HEADER_LIMIT + IMAGE_LIMIT + MAX_PROJECTION
RESPONSE_LIMIT = 4 + RESPONSE_HEADER_LIMIT + IMAGE_LIMIT
BOOTSTRAP = 'import sys;sys.path.insert(0,sys.argv[1]);from gcprofile.profile_worker import main;raise SystemExit(main())'
_HEADER_KEYS = {'schema_version', 'operation', 'arguments', 'image_bytes', 'projection_bytes'}
_ARGUMENTS = {'initialize': {'archive_sha256', 'manifest_sha256', 'interpreter'},
              'complete_setup': set(), 'setup_receipt': set(),
              'list': set(), 'resolve': {'alias'},
              'add': {'alias'}, 'use': {'alias'}, 'import': {'alias'}}
_READ_ONLY = frozenset(('list', 'resolve', 'setup_receipt'))
_ERROR_EXITS = {
    'invalid_worker_request': 2, 'invalid_projection': 2, 'profile_state_conflict': 5, 'profile_state_missing': 9,
    'image_invalid_database': 9, 'image_sqlite_settings': 9, 'image_sqlite_deadline': 9,
    'image_sqlite_vm_steps': 9, 'image_transaction_open': 9, 'image_too_large': 9,
    'image_sqlite_refused': 9, 'image_sqlite_resource': 9, 'worker_image_mismatch': 9, 'worker_response_limit': 9,
}


def make_request(operation, arguments, *, image=b'', projection=b''):
    if type(image) is not bytes or type(projection) is not bytes:
        raise ValueError('Expected bounded worker input bytes.')
    if len(image) > IMAGE_LIMIT or len(projection) > MAX_PROJECTION:
        raise ValueError('Expected bounded worker input bytes.')
    header = json.dumps({'schema_version': 1, 'operation': operation, 'arguments': arguments,
                         'image_bytes': len(image), 'projection_bytes': len(projection)},
                        ensure_ascii=True, allow_nan=False, separators=(',', ':')).encode('ascii')
    if len(header) > REQUEST_HEADER_LIMIT:
        raise ValueError('Expected bounded worker request metadata.')
    return len(header).to_bytes(4, 'big') + header + image + projection


def _decode(raw):
    if type(raw) is not bytes or not 4 < len(raw) <= REQUEST_LIMIT:
        raise ValueError
    length = int.from_bytes(raw[:4], 'big')
    end = 4 + length
    if not 0 < length <= REQUEST_HEADER_LIMIT or end > len(raw):
        raise ValueError
    header = decode_object(raw[4:end], REQUEST_HEADER_LIMIT)
    if (header.keys() != _HEADER_KEYS or type(header['schema_version']) is not int
            or header['schema_version'] != 1):
        raise ValueError
    operation = header['operation']
    arguments = header['arguments']
    if (type(operation) is not str or operation not in _ARGUMENTS or type(arguments) is not dict
            or arguments.keys() != _ARGUMENTS[operation]):
        raise ValueError
    image_size = header['image_bytes']
    projection_size = header['projection_bytes']
    if (type(image_size) is not int or type(projection_size) is not int or not 0 <= image_size <= IMAGE_LIMIT
            or not 0 <= projection_size <= MAX_PROJECTION or end + image_size + projection_size != len(raw)
            or (operation == 'import') != (projection_size > 0)):
        raise ValueError
    if operation == 'initialize':
        digest = arguments['archive_sha256']
        if type(digest) is not str or SHA256.fullmatch(digest) is None:
            raise ValueError
    if 'alias' in arguments:
        alias = arguments['alias']
        if operation != 'resolve' or alias is not None:
            if type(alias) is not str:
                raise ValueError
            safe_alias(alias)
    return operation, arguments, raw[end:end + image_size] or None, raw[end + image_size:]


def _response_alias(value):
    if type(value) is not str:
        raise ValueError
    return safe_alias(value)


def _validate_result(operation, result, image):
    if type(result) is not dict:
        raise ValueError
    if operation == 'list':
        if image or result.keys() != {'default', 'profiles'} or type(result['profiles']) is not list:
            raise ValueError
        default = _response_alias(result['default'])
        canonicals = set()
        claims = set()
        for record in result['profiles']:
            if type(record) is not dict or record.keys() != {'name', 'aliases'} or type(record['aliases']) is not list:
                raise ValueError
            name = _response_alias(record['name'])
            canonicals.add(name)
            for alias in (name, *record['aliases']):
                alias = _response_alias(alias)
                if alias in claims:
                    raise ValueError
                claims.add(alias)
        if default not in canonicals:
            raise ValueError
    elif operation == 'resolve':
        if image or result.keys() != {'name', 'instance_id'} or type(result['instance_id']) is not str:
            raise ValueError
        _response_alias(result['name'])
        instance = UUID(result['instance_id'])
        if instance.version != 4 or str(instance) != result['instance_id']:
            raise ValueError
    elif operation == 'setup_receipt':
        if image or result.keys() != {'archive_sha256', 'manifest_sha256', 'profile_name', 'profile_instance_id',
                                      'interpreter', 'state', 'default_alias'}:
            raise ValueError
        for key in ('archive_sha256', 'manifest_sha256'):
            if type(result[key]) is not str or SHA256.fullmatch(result[key]) is None:
                raise ValueError
        _response_alias(result['profile_name'])
        _response_alias(result['default_alias'])
        instance = UUID(result['profile_instance_id'])
        if instance.version != 4 or str(instance) != result['profile_instance_id']:
            raise ValueError
        if result['state'] not in STATES:
            raise ValueError
        if type(result['interpreter']) is not str or _interpreter(result['interpreter']) != result['interpreter']:
            raise ValueError
    elif result.keys() != {'changed'} or type(result['changed']) is not bool or result['changed'] != bool(image):
        raise ValueError


def accept_response(raw, operation, exit_code):
    """Validate one bounded response after the caller has checked native transport and cleanup."""
    try:
        if (type(raw) is not bytes or not 4 < len(raw) <= RESPONSE_LIMIT or type(operation) is not str
                or operation not in _ARGUMENTS or type(exit_code) is not int):
            raise ValueError
        length = int.from_bytes(raw[:4], 'big')
        end = 4 + length
        if not 0 < length <= RESPONSE_HEADER_LIMIT or end > len(raw):
            raise ValueError
        header = decode_object(raw[4:end], RESPONSE_HEADER_LIMIT)
        if (header.keys() != {'schema_version', 'ok', 'result', 'error', 'image_bytes'}
                or type(header['schema_version']) is not int or header['schema_version'] != 1
                or type(header['ok']) is not bool or type(header['image_bytes']) is not int
                or not 0 <= header['image_bytes'] <= IMAGE_LIMIT or end + header['image_bytes'] != len(raw)):
            raise ValueError
        error = header['error']
        result = header['result']
        image = raw[end:]
        if header['ok']:
            if exit_code != 0 or error is not None:
                raise ValueError
            _validate_result(operation, result, image)
            if image:
                _page_size(image)
        elif (type(error) is not str or _ERROR_EXITS.get(error) != exit_code
              or result is not None or image):
            raise ValueError
        return result, error, image
    except (ValueError, StateIsolationError):
        raise StateIsolationError('invalid_worker_response') from None


def _operation(registry, operation, arguments, projection):
    if operation == 'list':
        return registry.list()
    if operation == 'resolve':
        profile = registry.resolve(arguments['alias'])
        return {'name': profile.name, 'instance_id': profile.instance_id}
    if operation == 'setup_receipt':
        return registry.setup_receipt()
    if operation == 'initialize':
        changed = registry.initialize(arguments['archive_sha256'],
                                      manifest_sha256=arguments['manifest_sha256'],
                                      interpreter=arguments['interpreter'])
    elif operation == 'complete_setup':
        changed = registry.complete_setup()
    elif operation == 'add':
        changed = registry.add(arguments['alias'])
    elif operation == 'use':
        changed = registry.use(arguments['alias'])
    elif operation == 'import':
        changed = registry.import_projection(arguments['alias'], projection)
    else:
        raise ValueError
    return {'changed': changed}


def _encode(result, error, image):
    header = json.dumps({'schema_version': 1, 'ok': error is None, 'result': result,
                         'error': error, 'image_bytes': len(image)}, ensure_ascii=True,
                        allow_nan=False, separators=(',', ':')).encode('ascii')
    if len(header) > RESPONSE_HEADER_LIMIT:
        raise StateIsolationError('worker_response_limit')
    return len(header).to_bytes(4, 'big') + header + image


def _error(code, reason):
    return code, _encode(None, reason, b'')


def process(raw):
    """Return a private response; a new image is included only on a successful write."""
    try:
        operation, arguments, before, projection = _decode(raw)
    except ValueError:
        return _error(2, 'invalid_worker_request')
    if before is None and operation != 'initialize':
        return _error(9, 'profile_state_missing')
    try:
        result, after = _operate(before, lambda registry: _operation(registry, operation, arguments, projection))
        changed = after != before
        expected_change = False if operation in _READ_ONLY else result['changed']
        if changed != expected_change:
            raise StateIsolationError('worker_image_mismatch')
        return 0, _encode(result, None, after if changed else b'')
    except StateConflict:
        return _error(5, 'profile_state_conflict')
    except StateIsolationError as error:
        return _error(9, error.reason)
    except ValueError:
        return _error(2, 'invalid_projection' if operation == 'import' else 'invalid_worker_request')
    except MemoryError:
        return _error(9, 'image_sqlite_resource')


def main():
    if sys.stdin is None or sys.stdout is None or sys.stdin.isatty() or sys.stdout.isatty():
        return 2
    try:
        code, response = process(sys.stdin.buffer.read(REQUEST_LIMIT + 1))
        sys.stdout.buffer.write(response)
        sys.stdout.buffer.flush()
        return code
    except OSError:
        return 9


if __name__ == '__main__':
    raise SystemExit(main())
