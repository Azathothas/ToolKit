import argparse
import json
import os
import sys
from uuid import UUID

from .bundle import BundleFailure, verify_pinned
from .credential_state import CredentialState, CredentialStateFailure
from .journal import JournalFailure
from .measure_clock import offline_plan
from .measure_summary import MAX_INPUT_BYTES, summarize
from .measure_workload import MAX_WORKLOAD_BYTES, project as project_workload
from .metadata import local_path, preview, read_projection, safe_alias
from .profiles import Profile
from .usage import UsageFailure
from .winstate import StateIsolationError, default_root


VERSION = '0.1.0.dev0'
OPTION_VALUES = {'--profile', '--state-root', '--format'}
OPTION_FLAGS = {'--no-input', '--version'}
MESSAGES = {
    'consumer_auth_unverified': 'No verified consumer credential is available in this build.',
    'lifetime_release_unproven': 'The provider release contract is not verified.',
    'native_ssh_unverified': 'Native SSH runtime binding and host verification are unproven.',
    'workload_binding_unverified': 'Workload and artifact binding are not verified.',
    'windows_state_unavailable': 'Persistent state requires native Windows.',
    'setup_stage_orphaned': 'An interrupted setup left .gc-release-stage in the state root. '
                            'Remove that one directory after checking it, then run setup again.',
}
CAPABILITIES = {
    'profile.list': ('available', None),
    'profile.add': ('available', None),
    'profile.use': ('available', None),
    'profile.import-ag': ('available', None),
    'measure.plan': ('available', None),
    'measure.summarize': ('available', None),
    'measure.project-workload': ('available', None),
    'setup': ('available', None),
    'auth.status': ('available', None),
    'auth.logout': ('available', None),
    'runtime.status': ('unverified', 'consumer_auth_unverified'),
    'runtime.reconcile': ('unverified', 'consumer_auth_unverified'),
    'runtime.ssh': ('unverified', 'native_ssh_unverified'),
    'exec': ('unverified', 'workload_binding_unverified'),
    'artifact.put': ('unverified', 'workload_binding_unverified'),
    'artifact.get': ('unverified', 'workload_binding_unverified'),
    'artifact.log': ('unverified', 'workload_binding_unverified'),
    'auth.login': ('unverified', 'consumer_auth_unverified'),
    'cpu.list': ('unverified', 'consumer_auth_unverified'),
    'runtime.list': ('unverified', 'consumer_auth_unverified'),
    'usage.show': ('available', None),
    'usage.record': ('available', None),
    'runtime.start': ('unsupported', 'lifetime_release_unproven'),
    'runtime.stop': ('unsupported', 'lifetime_release_unproven'),
    'measure.run': ('unsupported', 'lifetime_release_unproven'),
}


class InvalidArguments(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, add_help=False, allow_abbrev=False, **kwargs)
        self.add_argument('-h', '--help', action='store_true', default=argparse.SUPPRESS,
                          help='Show help for this command.')

    def error(self, _message):
        raise InvalidArguments


def _parser(*, require_arguments=True):
    parser = Parser(prog='gc_profile', description='Consumer Colab CPU development. Offline source build.')
    parser.set_defaults(help_topic=None)
    topics = {None: parser}
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    parser.add_argument('--profile', type=safe_alias)
    parser.add_argument('--state-root', type=local_path)
    parser.add_argument('--no-input', action='store_true')
    parser.add_argument('--version', action='store_true')
    root = parser.add_subparsers()

    def command(parent, label, description, identity=None):
        child = parent.add_parser(label, help=description, description=description)
        topic = identity or label
        child.set_defaults(command=topic, help_topic=topic)
        topics[topic] = child
        return child

    def group(label, description):
        child = root.add_parser(label, help=description, description=description)
        child.set_defaults(help_topic=label)
        topics[label] = child
        return child.add_subparsers(required=require_arguments)

    command(root, 'doctor', 'Report build capabilities and blockers.').add_argument('--online', action='store_true')
    installer = command(root, 'setup', 'Publish a pinned offline bundle into a private state root.')
    installer.add_argument('--bundle', type=local_path, required=require_arguments)
    installer.add_argument('--archive-sha256', type=_sha256, required=require_arguments,
                           help='Archive digest from the independent distribution channel.')
    profiles = group('profile', 'Inspect and select local profiles.')
    command(profiles, 'list', 'List local profiles and the current default.', 'profile.list')
    creator = command(profiles, 'add', 'Add one local profile alias.', 'profile.add')
    creator.add_argument('alias', type=safe_alias, nargs=None if require_arguments else '?')
    selector = command(profiles, 'use', 'Select the default local profile.', 'profile.use')
    selector.add_argument('alias', type=safe_alias, nargs=None if require_arguments else '?')
    importer = command(profiles, 'import-ag', 'Project approved ag_profile metadata into one alias.',
                       'profile.import-ag')
    importer.add_argument('alias', type=safe_alias, nargs=None if require_arguments else '?')
    importer.add_argument('--source', type=local_path, required=require_arguments)
    importer.add_argument('--dry-run', action='store_true')
    auth = group('auth', 'Google authentication and the local binding record.')
    command(auth, 'login', 'Unavailable: no approved OAuth client or credential flow.', 'auth.login')
    command(auth, 'status', 'Report the local binding state without a live check.', 'auth.status')
    logout = command(auth, 'logout', 'Forget the local binding reference.', 'auth.logout')
    logout.add_argument('--approve-logout', action='store_true', required=require_arguments)
    cpu = group('cpu', 'CPU configuration eligibility.')
    command(cpu, 'list', 'Unavailable: no verified consumer eligibility.', 'cpu.list')
    usage = group('usage', 'Account-level Colab compute units.')
    command(usage, 'show', 'Report the latest local CCU observation.', 'usage.show')
    recorder = command(usage, 'record', 'Record one observed CCU balance.', 'usage.record')
    recorder.add_argument('--remaining-ccu', required=require_arguments)
    recorder.add_argument('--observed-at', required=require_arguments)
    runtime = group('runtime', 'First-party runtime lifecycle.')
    command(runtime, 'list', 'Unavailable: no verified consumer access.', 'runtime.list')
    status = command(runtime, 'status', 'Report one runtime without adopting it.', 'runtime.status')
    address = status.add_mutually_exclusive_group(required=require_arguments)
    address.add_argument('--name', type=safe_alias)
    address.add_argument('--runtime-id', type=_resource_id)
    reconcile = command(runtime, 'reconcile', 'Observe a pending operation without a write.',
                        'runtime.reconcile')
    reconcile.add_argument('--operation-id', type=_uuid4, required=require_arguments)
    for mutation, approval in [('start', 'create'), ('stop', 'stop')]:
        sub = command(runtime, mutation, 'Unavailable: safe release is unproven.', f'runtime.{mutation}')
        sub.add_argument('--name', type=safe_alias, required=require_arguments)
        sub.add_argument('--operation-id', type=_uuid4, required=require_arguments)
        sub.add_argument(f'--approve-{approval}', action='store_true', required=require_arguments)
        if mutation == 'start':
            sub.add_argument('--shape', choices=('standard', 'highmem'), required=require_arguments)
        else:
            sub.add_argument('--lifetime-id', type=_uuid4, required=require_arguments)
    ssh = command(runtime, 'ssh', 'Unavailable: native SSH binding is unproven.', 'runtime.ssh')
    ssh.add_argument('--name', type=safe_alias, required=require_arguments)
    ssh.add_argument('--lifetime-id', type=_uuid4, required=require_arguments)
    ssh.add_argument('--attempt-id', type=_uuid4, required=require_arguments)
    ssh.add_argument('arguments', nargs='*')
    execute = command(root, 'exec', 'Unavailable: workload binding is unproven.')
    execute.add_argument('--name', type=safe_alias, required=require_arguments)
    execute.add_argument('--lifetime-id', type=_uuid4, required=require_arguments)
    execute.add_argument('--attempt-id', type=_uuid4, required=require_arguments)
    execute.add_argument('--file', type=local_path, required=require_arguments)
    execute.add_argument('--timeout', type=float, required=require_arguments)
    execute.add_argument('arguments', nargs='*')
    artifacts = group('artifact', 'Bounded remote artifact transfer.')
    put = command(artifacts, 'put', 'Unavailable: workload binding is unproven.', 'artifact.put')
    put.add_argument('--name', type=safe_alias, required=require_arguments)
    put.add_argument('--lifetime-id', type=_uuid4, required=require_arguments)
    put.add_argument('--operation-id', type=_uuid4, required=require_arguments)
    put.add_argument('--run-id', type=_uuid4, required=require_arguments)
    put.add_argument('--source', type=local_path, required=require_arguments)
    put.add_argument('--remote', required=require_arguments)
    fetch = command(artifacts, 'get', 'Unavailable: workload binding is unproven.', 'artifact.get')
    fetch.add_argument('--name', type=safe_alias, required=require_arguments)
    fetch.add_argument('--lifetime-id', type=_uuid4, required=require_arguments)
    fetch.add_argument('--run-id', type=_uuid4, required=require_arguments)
    fetch.add_argument('--remote', required=require_arguments)
    fetch.add_argument('--output', type=local_path, required=require_arguments)
    logs = command(artifacts, 'log', 'Unavailable: workload binding is unproven.', 'artifact.log')
    logs.add_argument('--name', type=safe_alias, required=require_arguments)
    logs.add_argument('--lifetime-id', type=_uuid4, required=require_arguments)
    logs.add_argument('--run-id', type=_uuid4, required=require_arguments)
    logs.add_argument('--output', type=local_path, required=require_arguments)
    measure = group('measure', 'Plan a CPU measurement without allocating a runtime.')
    command(measure, 'plan', 'Print trial cutoffs without creating a runtime.', 'measure.plan')
    summary = command(measure, 'summarize', 'Summarize an offline trial manifest batch.', 'measure.summarize')
    summary.add_argument('--stdin', action='store_true', required=require_arguments,
                         help='Read one UTF-8 manifest batch from redirected standard input.')
    projection = command(measure, 'project-workload',
                         'Project one fixed-workload guest report for offline summary.',
                         'measure.project-workload')
    projection.add_argument('--stdin', action='store_true', required=require_arguments,
                            help='Read one bounded UTF-8 workload report from redirected standard input.')
    command(measure, 'run', 'Unavailable: automatic measurement is gated.', 'measure.run')
    return parser, topics


def _sha256(value):
    if len(value) != 64 or any(character not in '0123456789abcdef' for character in value):
        raise ValueError('Expected a lowercase SHA-256 digest.')
    return value


def _resource_id(value):
    if not 1 <= len(value) <= 512 or any(character not in
                                         'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/_.:-'
                                         for character in value):
        raise ValueError('Expected a provider resource identifier.')
    return value


def _uuid4(value):
    parsed = UUID(value)
    if parsed.version != 4 or str(parsed) != value:
        raise ValueError('Expected a canonical UUID4.')
    return value


def _split_global(argv):
    globals_ = []
    rest = []
    selected = {}
    seen_command_options = set()
    wants_help = False
    invalid = False
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == '--':
            rest.extend(argv[index:])
            break
        key, marker, value = token.partition('=')
        if key not in OPTION_VALUES | OPTION_FLAGS:
            if key == '-h':
                key = '--help'
            if key == '--help' and not marker:
                wants_help = True
            if key.startswith('--'):
                if key in seen_command_options:
                    invalid = True
                seen_command_options.add(key)
            rest.append(token)
            index += 1
            continue
        if key in OPTION_VALUES and not marker:
            if index + 1 == len(argv) or argv[index + 1].startswith('-'):
                invalid = True
                index += 1
                continue
            index += 1
            value = argv[index]
        if key in OPTION_FLAGS and marker:
            invalid = True
        if key in selected:
            invalid = True
        selected.setdefault(key, set()).add(value)
        globals_.append(f'{key}={value}' if key in OPTION_VALUES else key)
        index += 1
    return globals_ + rest, selected.get('--format') == {'json'}, invalid, wants_help


def _write(stream, text):
    try:
        stream.buffer.write(text.encode('utf-8'))
        stream.buffer.flush()
    except OSError:
        # CPython may flush pending bytes again at shutdown, replacing the exit code.
        try:
            with open(os.devnull, 'wb') as sink:
                os.dup2(sink.fileno(), stream.fileno())
        except OSError:
            pass
        return False
    return True


def _emit(json_mode, command, profile, result, error):
    if json_mode:
        envelope = {'schema_version': 1, 'ok': error is None, 'command': command,
                    'profile': profile, 'result': result, 'error': error}
        data = json.dumps(envelope, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n'
        return _write(sys.stdout, data)
    if result is not None:
        if command == 'help':
            data = result['help']
        elif command == 'version':
            data = f'gc_profile {result["version"]}\n'
        elif command == 'doctor':
            lines = ['Offline source build. Google access is disabled; setup publishes a pinned local release.',
                     f'state: {result["state"]}']
            for capability, record in result['capabilities'].items():
                reason = f' ({record["reason"]})' if record['reason'] else ''
                lines.append(f'{capability}: {record["status"]}{reason}')
            data = '\n'.join(lines) + '\n'
        else:
            data = json.dumps(result, ensure_ascii=False, indent=2) + '\n'
        if not _write(sys.stdout, data):
            return False
    if error is not None:
        return _write(sys.stderr, f'{error["code"]}: {error["message"]}\n')
    return True


def _stdin_bytes(limit):
    if sys.stdin is None or sys.stdin.isatty():
        raise InvalidArguments
    return sys.stdin.buffer.read(limit + 1)


def _setup(args):
    from . import setup as setups
    verified = verify_pinned(args.bundle, args.archive_sha256)
    root = args.state_root if args.state_root is not None else default_root()
    return setups.setup(root, verified)


def _doctor(args):
    from . import journal
    result = {'mode': 'offline', 'distribution_pin': None, 'isolation_ready': False,
              'suggested_profile': 'acct1-pro', 'state': 'absent', 'default': None,
              'profiles': 0, 'selected': None,
              'capabilities': {name: {'status': status, 'reason': reason}
                               for name, (status, reason) in CAPABILITIES.items()}}
    try:
        root = journal.state_root(args.state_root)
        receipt = journal.setup_receipt(root)
        listing = journal.list_profiles(root)
    except JournalFailure as failure:
        if failure.code == 'profile_state_incomplete':
            result['state'] = 'incomplete'
            return result
        if failure.code != 'profile_state_missing':
            raise
        try:
            present = root.is_dir() and any(root.iterdir())
        except OSError:
            present = False
        result['state'] = 'unrecognized' if present else 'absent'
        return result
    result['state'] = receipt['state']
    result['distribution_pin'] = receipt['archive_sha256']
    result['default'] = listing['default']
    result['profiles'] = len(listing['profiles'])
    result['isolation_ready'] = receipt['state'] == 'complete'
    if args.profile is not None:
        result['selected'] = journal.resolve_profile(root, args.profile)
    return result


def _run(args):
    command = args.command
    if command == 'setup':
        return _setup(args), None
    if command == 'doctor' and not args.online:
        return _doctor(args), None
    if command in ('auth.status', 'auth.logout'):
        from . import journal
        root = journal.state_root(args.state_root)
        resolved = journal.resolve_profile(root, args.profile)
        args.profile = resolved['name']
        state = CredentialState(root)
        if command == 'auth.status':
            record = state.status(resolved['name'])
            record['live_check'] = 'unavailable'
            record['reason'] = None if record['state'] in ('unbound', 'logged_out')                 else 'consumer_auth_unverified'
            return record, None
        return state.logout(resolved['name']), None
    if command.startswith('profile.'):
        from . import journal
        if command == 'profile.import-ag' and args.dry_run:
            return preview(args.alias, args.source), None
        root = journal.state_root(args.state_root)
        if command == 'profile.list':
            return journal.list_profiles(root), None
        if command == 'profile.add':
            return journal.add_profile(root, args.alias), None
        if command == 'profile.use':
            return journal.use_profile(root, args.alias), None
        return journal.import_projection(root, args.alias, read_projection(args.source)), None
    if command == 'measure.plan':
        return offline_plan(), None
    if command == 'measure.summarize':
        return summarize(_stdin_bytes(MAX_INPUT_BYTES), profile=args.profile), None
    if command == 'measure.project-workload':
        if args.profile is not None:
            raise InvalidArguments
        return project_workload(_stdin_bytes(MAX_WORKLOAD_BYTES)), None
    if command in ('usage.show', 'usage.record'):
        from . import journal, usage as usage_ledger
        root = journal.state_root(args.state_root)
        resolved = journal.resolve_profile(root, args.profile)
        args.profile = resolved['name']
        profile = Profile(resolved['name'], resolved['instance_id'])
        if command == 'usage.record':
            return usage_ledger.record(root, profile, args.remaining_ccu, args.observed_at), None
        return usage_ledger.show(root, profile), None
    if command == 'doctor':
        return None, 'consumer_auth_unverified'
    return None, CAPABILITIES[command][1]


def _error(code, message, operation_id=None):
    return {'code': code, 'message': message, 'retryable': False, 'operation_id': operation_id}


def main(argv):
    tokens, json_mode, invalid, wants_help = _split_global(argv)
    profile = command = operation_id = result = error = None
    code = 0
    try:
        if invalid:
            raise InvalidArguments
        parser, _ = _parser(require_arguments=not wants_help)
        args = parser.parse_args(tokens)
        profile = args.profile
        command = getattr(args, 'command', None)
        operation_id = getattr(args, 'operation_id', None)
        if args.state_root is not None and not args.state_root.is_absolute():
            raise InvalidArguments
        if args.state_root is not None and args.state_root.exists() and not args.state_root.is_dir():
            raise InvalidArguments
        if args.version:
            if args.help_topic is not None or wants_help:
                raise InvalidArguments
            command, result = 'version', {'version': VERSION}
        elif getattr(args, 'help', False):
            _, topics = _parser()
            command, result = 'help', {'help': topics[args.help_topic].format_help()}
        elif command is None:
            raise InvalidArguments
        else:
            result, reason = _run(args)
            profile = getattr(args, 'profile', None)
            if reason:
                code, error = 4, _error(reason, MESSAGES[reason], operation_id)
    except InvalidArguments:
        code, error = 2, _error('invalid_arguments', 'Invalid arguments. See --help.')
    except BundleFailure as failure:
        code = 2 if failure.code in ('bundle_source_invalid', 'bundle_too_large') else 5
        error = _error(failure.code, str(failure), operation_id)
    except StateIsolationError as refusal:
        if refusal.reason == 'windows_state_unavailable':
            code = 4
            error = _error(refusal.reason, MESSAGES[refusal.reason], operation_id)
        else:
            code = 2 if refusal.reason in ('invalid_state_root', 'setup_bundle_invalid') else 5
            error = _error(refusal.reason,
                           MESSAGES.get(refusal.reason) or f'Setup refused: {refusal.reason}.',
                           operation_id)
    except JournalFailure as failure:
        code, error = failure.exit_code, _error(failure.code, str(failure), operation_id)
    except CredentialStateFailure as failure:
        code, error = 5, _error(failure.code, str(failure), operation_id)
    except UsageFailure as failure:
        code = 2 if failure.code == 'usage_invalid' else 9 if failure.code.startswith(
            ('usage_ledger', 'usage_state')) else 5
        error = _error(failure.code, str(failure), operation_id)
    except ValueError:
        code = 2
        if command == 'usage.record':
            error = _error('invalid_usage_observation',
                           'Expected a nonnegative CCU value and a UTC timestamp.')
        elif command == 'measure.summarize':
            error = _error('invalid_measurement_manifest', 'Expected a supported offline measurement manifest.')
        elif command == 'measure.project-workload':
            error = _error('invalid_workload_report', 'Expected one complete supported workload report.')
        else:
            error = _error('invalid_projection', 'Expected approved metadata matching the requested alias.')
    except KeyboardInterrupt:
        code, error = 130, _error('interrupted', 'Interrupted.', operation_id)
    except OSError:
        code = 9
        message = ('Could not read the redirected measurement manifest.' if command == 'measure.summarize'
                   else 'Could not read the redirected workload report.' if command == 'measure.project-workload'
                   else 'Could not read the selected local projection.')
        error = _error('local_io', message)
    try:
        return code if _emit(json_mode, command, profile, result, error) else 9
    except KeyboardInterrupt:
        return 130
