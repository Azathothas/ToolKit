"""Local Job Object fixture for an explicit, already validated Windows launch."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import os
import re
from subprocess import list2cmdline
import time
from typing import Literal


MAX_TIMEOUT_SECONDS = 60
MAX_CAPTURE_BYTES = 8 * 1024 * 1024
# The largest request a caller may hand a child: two maximum frames, still well
# below the capture budget so a response can always be read back.
MAX_STDIN_BYTES = 2 * 1024 * 1024
# The packaged profile worker moves at most about 1.2 MiB each way: a 1 MiB
# SQLite image plus its header and 16 KiB projection. A measured packaged
# CPython 3.13 worker holding such a frame peaked near 15 MiB of commit charge.
# 256 MiB leaves more than an order of magnitude of headroom for SQLite page
# cache and transient copies while still bounding a runaway worker. The cap is
# per process (ProcessMemoryLimit), so it does not aggregate job members.
DEFAULT_PROCESS_MEMORY_LIMIT_BYTES = 256 * 1024 * 1024
MAX_PROCESS_MEMORY_LIMIT_BYTES = 16 * 1024 * 1024 * 1024
_MAX_UTF16_UNITS = 32767
_DRIVE_PATH = re.compile(r'[A-Za-z]:[\\/][^<>:"|?*\x00-\x1f]*')


@dataclass(frozen=True)
class LaunchError:
    stage: str
    winerror: int | None = None


@dataclass(frozen=True)
class CaptureLimits:
    per_stream_bytes: int = 2 * 1024 * 1024
    total_bytes: int = 4 * 1024 * 1024


@dataclass(frozen=True)
class LaunchResult:
    status: Literal['exited', 'timed_out', 'invalid_input', 'unsupported', 'failed',
                    'capture_limit', 'capture_failed', 'cleanup_failed']
    exit_code: int | None = None
    error: LaunchError | None = None
    cleanup_errors: tuple[LaunchError, ...] = ()
    stdout: bytes = b''
    stderr: bytes = b''


@dataclass(frozen=True)
class LimitedLaunchResult(LaunchResult):
    """LaunchResult that records the Job Object process-memory cap requested."""
    process_memory_limit_bytes: int = 0


class _InvalidInput(ValueError):
    pass


def _units(text, stage):
    if not isinstance(text, str) or len(text) > _MAX_UTF16_UNITS or '\0' in text:
        raise _InvalidInput(stage)
    try:
        return len(text.encode('utf-16-le')) // 2
    except UnicodeError:
        raise _InvalidInput(stage) from None


def _drive_path(path, stage):
    try:
        spelling = os.fspath(path)
    except TypeError:
        raise _InvalidInput(stage) from None
    if _units(spelling, stage) >= _MAX_UTF16_UNITS or not _DRIVE_PATH.fullmatch(spelling):
        raise _InvalidInput(stage)
    return spelling


def _command_line(executable, argv):
    if (isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence)
            or not 0 < len(argv) < _MAX_UTF16_UNITS):
        raise _InvalidInput('argv')
    arguments = tuple(argv)
    if not arguments or arguments[0] != executable:
        raise _InvalidInput('argv')
    units = 0
    for argument in arguments:
        units += _units(argument, 'argv') + 1
        if units > _MAX_UTF16_UNITS:
            raise _InvalidInput('argv')
    command_line = list2cmdline(arguments)
    if _units(command_line, 'argv') + 1 > _MAX_UTF16_UNITS:
        raise _InvalidInput('argv')
    return command_line


def _environment_entries(env):
    if not isinstance(env, Mapping):
        raise _InvalidInput('environment')
    entries = []
    units = 1
    for name, value in env.items():
        if not isinstance(name, str) or not name or '=' in name:
            raise _InvalidInput('environment')
        units += _units(name, 'environment') + _units(value, 'environment') + 2
        if units > _MAX_UTF16_UNITS:
            raise _InvalidInput('environment')
        entries.append((name, value))
    return entries


def run_job(*, executable, argv, cwd, env, timeout, capture: CaptureLimits | None = None,
            process_memory_limit_bytes: int | None = None,
            stdin_payload: bytes = b'',
            expected_image_identity: tuple | None = None) -> LaunchResult:
    """Run one trusted native executable with MS C runtime argv quoting.

    Pass a drive-absolute .exe path, that same spelling as argv[0], a
    drive-absolute cwd, and the complete private environment (not an overlay).
    Paths, executable identity, and environment policy must already be validated
    by the caller. This fixture is not a sandbox for the child or its user.

    timeout is in seconds, in (0, MAX_TIMEOUT_SECONDS]. Input validation
    precedes the monotonic budget, which covers native setup, the wait and live
    reads. A root signal or live capture event observed at or after the cutoff
    is a timeout. The environment block is limited to 32,767 UTF-16 units.

    By default no handles are inherited. Capture supplies EOF stdin and
    returns separate raw byte streams, with no sink or input payload. Only the
    three stdio handles are inherited. Their parent copies are temporarily
    inheritable through CreateProcessW. Use capture in a dedicated launcher
    process or serialize it with any unrelated broad-inheritance launches in
    that process; this function cannot coordinate with third-party launchers.

    process_memory_limit_bytes sets the job's ProcessMemoryLimit, so a member
    process that commits more than that many bytes fails its own allocation
    instead of exhausting the host; the cap is per process, not aggregated over
    the job. A call that sets it returns LimitedLaunchResult, whose
    process_memory_limit_bytes records the value, so a cap is never applied
    silently. An unset limit leaves the job uncapped and is not reported.
    DEFAULT_PROCESS_MEMORY_LIMIT_BYTES is the value sized for the packaged
    profile worker.

    On exit, deadline, or capture failure/overflow, remaining job members are
    terminated. Job termination is observed for up to one second. Capture then
    has up to one additional second to drain buffered bytes and confirm both
    writers are closed. These budgets bound polling; they cannot cancel a
    synchronous Win32 call or bound OS scheduling delays.

    'exited' returns the observed uint32 exit code, including nonzero codes.
    Exactly filling a byte budget is allowed. Output beyond a budget returns
    'capture_limit', with bounded prefixes; on timeout the status remains
    'timed_out'. 'capture_failed' returns at most the prefix read before the
    failure. No bytes are returned when cleanup is unconfirmed. KeyboardInterrupt
    propagates after cleanup. Atomic Job Object containment is never retried.
    """
    try:
        executable = _drive_path(executable, 'executable')
        if not executable.lower().endswith('.exe'):
            raise _InvalidInput('executable')
        cwd = _drive_path(cwd, 'cwd')
        if type(timeout) not in (float, int) or not 0 < timeout <= MAX_TIMEOUT_SECONDS:
            raise _InvalidInput('timeout')
        if type(stdin_payload) is not bytes or len(stdin_payload) > MAX_STDIN_BYTES:
            raise _InvalidInput('stdin_payload')
        if stdin_payload and capture is None:
            raise _InvalidInput('stdin_payload')
        if expected_image_identity is not None and (
                type(expected_image_identity) is not tuple or len(expected_image_identity) != 3
                or any(type(value) is not int for value in expected_image_identity)):
            raise _InvalidInput('image_identity')
        if capture is not None and (type(capture) is not CaptureLimits or any(
                type(limit) is not int or not 0 <= limit <= MAX_CAPTURE_BYTES
                for limit in (capture.per_stream_bytes, capture.total_bytes))):
            raise _InvalidInput('capture')
        if process_memory_limit_bytes is not None and (
                type(process_memory_limit_bytes) is not int
                or not 0 < process_memory_limit_bytes <= MAX_PROCESS_MEMORY_LIMIT_BYTES):
            raise _InvalidInput('memory_limit')
        command_line = _command_line(executable, argv)
        entries = _environment_entries(env)
    except _InvalidInput as error:
        return LaunchResult('invalid_input', error=LaunchError(error.args[0]))
    if os.name != 'nt':
        return LaunchResult('unsupported', error=LaunchError('platform'))

    deadline = time.monotonic() + timeout
    try:
        from . import _winlaunch_native
    except (AttributeError, OSError) as error:
        return LaunchResult('unsupported', error=LaunchError('native_api', getattr(error, 'winerror', None)))
    return _winlaunch_native.run(executable, command_line, cwd, entries, deadline, capture,
                                 process_memory_limit_bytes, stdin_payload, expected_image_identity)


def image_identity(path: str) -> tuple:
    """Return the NTFS identity Windows will use to recognise this file.

    Call it immediately before launch to compare against the mapped image. The
    comparison narrows a path-replacement window; it does not close it.
    """
    if os.name != 'nt':
        raise OSError('Image identity requires Windows.')
    from . import _winlaunch_native

    return _winlaunch_native.image_identity(path)
