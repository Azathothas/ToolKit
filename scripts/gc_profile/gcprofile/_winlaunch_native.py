"""Win32 process creation and Job Object lifetime for winlaunch."""

from contextlib import ExitStack, contextmanager
import ctypes as c
from ctypes import wintypes as w
from dataclasses import replace
from functools import cmp_to_key
import math
import threading
import time

from .winlaunch import LaunchError, LaunchResult, LimitedLaunchResult


_JOB_LIST_ATTRIBUTE = 0x0002000d  # PROC_THREAD_ATTRIBUTE_JOB_LIST
_HANDLE_LIST_ATTRIBUTE = 0x00020002  # PROC_THREAD_ATTRIBUTE_HANDLE_LIST
_STARTF_USESTDHANDLES = 0x00000100
_HANDLE_FLAG_INHERIT = 1
_BASIC_ACCOUNTING_INFORMATION = 1
_EXTENDED_LIMIT_INFORMATION = 9
_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
_CREATE_SUSPENDED = 0x00000004
_DEBUG_ONLY_THIS_PROCESS = 0x00000002
_DETACHED_PROCESS = 0x00000008
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATION_FLAGS = (_CREATE_SUSPENDED | _DETACHED_PROCESS | _CREATE_UNICODE_ENVIRONMENT
                   | _EXTENDED_STARTUPINFO_PRESENT)
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258
_DWORD_ERROR = 0xffffffff
_ERROR_INSUFFICIENT_BUFFER = 122
_UNSUPPORTED_ATTRIBUTE_ERRORS = (50, 87, 120)  # NOT_SUPPORTED, INVALID_PARAMETER, CALL_NOT_IMPLEMENTED
_CLEANUP_SECONDS = 1
_FINAL_DRAIN_SECONDS = 1
_PIPE_CHUNK_BYTES = 16 * 1024
_STDIN_CHUNK_BYTES = 16 * 1024  # Below the default 64 KiB pipe buffer, so one write cannot block.
_CAPTURE_WAIT_MILLISECONDS = 5
_PIPE_CLOSED_ERRORS = (109, 232)  # ERROR_BROKEN_PIPE, ERROR_NO_DATA


class _BasicLimitInformation(c.Structure):
    _fields_ = [('per_process_time', c.c_int64), ('per_job_time', c.c_int64),
                ('flags', w.DWORD), ('min_working_set', c.c_size_t),
                ('max_working_set', c.c_size_t), ('active_process_limit', w.DWORD),
                ('affinity', c.c_size_t), ('priority_class', w.DWORD),
                ('scheduling_class', w.DWORD)]


class _IoCounters(c.Structure):
    _fields_ = [('read_operations', c.c_uint64), ('write_operations', c.c_uint64),
                ('other_operations', c.c_uint64), ('read_bytes', c.c_uint64),
                ('write_bytes', c.c_uint64), ('other_bytes', c.c_uint64)]


class _ExtendedLimitInformation(c.Structure):
    _fields_ = [('basic', _BasicLimitInformation), ('io', _IoCounters),
                ('process_memory_limit', c.c_size_t), ('job_memory_limit', c.c_size_t),
                ('peak_process_memory', c.c_size_t), ('peak_job_memory', c.c_size_t)]


class _BasicAccountingInformation(c.Structure):
    _fields_ = [('total_user_time', c.c_int64), ('total_kernel_time', c.c_int64),
                ('period_user_time', c.c_int64), ('period_kernel_time', c.c_int64),
                ('page_faults', w.DWORD), ('total_processes', w.DWORD),
                ('active_processes', w.DWORD), ('terminated_processes', w.DWORD)]


class _StartupInfo(c.Structure):
    _fields_ = [('size', w.DWORD), ('reserved', w.LPWSTR), ('desktop', w.LPWSTR),
                ('title', w.LPWSTR), ('x', w.DWORD), ('y', w.DWORD),
                ('x_size', w.DWORD), ('y_size', w.DWORD), ('x_chars', w.DWORD),
                ('y_chars', w.DWORD), ('fill', w.DWORD), ('flags', w.DWORD),
                ('show', w.WORD), ('reserved_size', w.WORD), ('reserved_data', w.LPVOID),
                ('stdin', w.HANDLE), ('stdout', w.HANDLE), ('stderr', w.HANDLE)]


class _StartupInfoEx(c.Structure):
    _fields_ = [('startup', _StartupInfo), ('attributes', w.LPVOID)]


class _ProcessInformation(c.Structure):
    _fields_ = [('process', w.HANDLE), ('thread', w.HANDLE), ('pid', w.DWORD), ('tid', w.DWORD)]


_kernel = c.WinDLL('kernel32.dll', use_last_error=True, winmode=0x00000800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
_ptr = c.POINTER


def _api(name, result, *args):
    function = getattr(_kernel, name)
    function.restype = result
    function.argtypes = args
    return function


_create_job = _api('CreateJobObjectW', w.HANDLE, w.LPVOID, w.LPCWSTR)
_set_job = _api('SetInformationJobObject', w.BOOL, w.HANDLE, c.c_int, w.LPVOID, w.DWORD)
_query_job = _api('QueryInformationJobObject', w.BOOL, w.HANDLE, c.c_int, w.LPVOID, w.DWORD, _ptr(w.DWORD))
_terminate_job = _api('TerminateJobObject', w.BOOL, w.HANDLE, w.UINT)
_terminate_process = _api('TerminateProcess', w.BOOL, w.HANDLE, w.UINT)
_close_handle = _api('CloseHandle', w.BOOL, w.HANDLE)
_create_pipe = _api('CreatePipe', w.BOOL, _ptr(w.HANDLE), _ptr(w.HANDLE), w.LPVOID, w.DWORD)
_set_handle_info = _api('SetHandleInformation', w.BOOL, w.HANDLE, w.DWORD, w.DWORD)
_peek_pipe = _api('PeekNamedPipe', w.BOOL, w.HANDLE, w.LPVOID, w.DWORD, _ptr(w.DWORD), _ptr(w.DWORD), _ptr(w.DWORD))
_read_pipe = _api('ReadFile', w.BOOL, w.HANDLE, w.LPVOID, w.DWORD, _ptr(w.DWORD), w.LPVOID)
_write_pipe = _api('WriteFile', w.BOOL, w.HANDLE, w.LPVOID, w.DWORD, _ptr(w.DWORD), w.LPVOID)
_init_attributes = _api('InitializeProcThreadAttributeList', w.BOOL,
                        w.LPVOID, w.DWORD, w.DWORD, _ptr(c.c_size_t))
_set_attribute = _api('UpdateProcThreadAttribute', w.BOOL,
                      w.LPVOID, w.DWORD, c.c_size_t, w.LPVOID, c.c_size_t, w.LPVOID, _ptr(c.c_size_t))
_delete_attributes = _api('DeleteProcThreadAttributeList', None, w.LPVOID)
_create_process = _api('CreateProcessW', w.BOOL, w.LPCWSTR, _ptr(c.c_wchar), w.LPVOID, w.LPVOID,
                       w.BOOL, w.DWORD, w.LPVOID, w.LPCWSTR, _ptr(_StartupInfoEx), _ptr(_ProcessInformation))
_is_process_in_job = _api('IsProcessInJob', w.BOOL, w.HANDLE, w.HANDLE, _ptr(w.BOOL))
_resume_thread = _api('ResumeThread', w.DWORD, w.HANDLE)
_wait = _api('WaitForSingleObject', w.DWORD, w.HANDLE, w.DWORD)
_exit_code = _api('GetExitCodeProcess', w.BOOL, w.HANDLE, _ptr(w.DWORD))
class _DebugImage(c.Structure):
    _fields_ = [('file', w.HANDLE), ('process', w.HANDLE), ('thread', w.HANDLE), ('base', w.LPVOID),
                ('debug_offset', w.DWORD), ('debug_size', w.DWORD), ('tls', w.LPVOID),
                ('start', w.LPVOID), ('name', w.LPVOID), ('unicode', w.WORD)]


class _DebugException(c.Structure):
    _fields_ = [('code', w.DWORD), ('flags', w.DWORD), ('nested', w.LPVOID), ('address', w.LPVOID),
                ('count', w.DWORD), ('parameters', c.c_size_t * 15), ('first_chance', w.DWORD)]


class _DebugData(c.Union):
    _fields_ = [('image', _DebugImage), ('dll_file', w.HANDLE), ('exit_code', w.DWORD),
                ('exception', _DebugException)]


class _DebugEvent(c.Structure):
    _anonymous_ = ('data',)
    _fields_ = [('code', w.DWORD), ('pid', w.DWORD), ('tid', w.DWORD), ('data', _DebugData)]


_compare = _api('CompareStringOrdinal', c.c_int, w.LPCWSTR, c.c_int, w.LPCWSTR, c.c_int, w.BOOL)
_wait_debug = _api('WaitForDebugEvent', w.BOOL, _ptr(_DebugEvent), w.DWORD)
_continue_debug = _api('ContinueDebugEvent', w.BOOL, w.DWORD, w.DWORD, w.DWORD)
_detach_debug = _api('DebugActiveProcessStop', w.BOOL, w.DWORD)


class _NativeFailure(Exception):
    def __init__(self, stage, winerror=None, *, status='failed'):
        self.error = LaunchError(stage, winerror)
        self.status = status
        super().__init__(stage, winerror)


def _require(success, stage):
    if not success:
        raise _NativeFailure(stage, c.get_last_error())


def _compare_names(left, right):
    result = _compare(left[0], -1, right[0], -1, True)
    _require(result, 'environment_sort')
    return result - 2  # CSTR_EQUAL


def _environment(entries):
    ordered = sorted(entries, key=cmp_to_key(_compare_names))
    for left, right in zip(ordered, ordered[1:]):
        if _compare_names(left, right) == 0:
            raise _NativeFailure('environment', status='invalid_input')
    block = ''.join(f'{name}={value}\0' for name, value in ordered)
    return c.create_unicode_buffer(block or '\0')


def _handle_attribute(attributes, kind, handles, stage):
    if not _set_attribute(attributes, 0, kind, handles, c.sizeof(handles), None, None):
        error = c.get_last_error()
        status = 'unsupported' if error in _UNSUPPORTED_ATTRIBUTE_ERRORS else 'failed'
        raise _NativeFailure(stage, error, status=status)


@contextmanager
def _job_attributes(job, stdio=()):
    size = c.c_size_t()
    count = 2 if stdio else 1
    if _init_attributes(None, count, 0, c.byref(size)):
        raise _NativeFailure('attribute_size')
    error = c.get_last_error()
    if error != _ERROR_INSUFFICIENT_BUFFER or not size.value:
        raise _NativeFailure('attribute_size', error)
    attributes = c.create_string_buffer(size.value)
    _require(_init_attributes(attributes, count, 0, c.byref(size)), 'attribute_init')
    try:
        jobs = (w.HANDLE * 1)(job)
        _handle_attribute(attributes, _JOB_LIST_ATTRIBUTE, jobs, 'job_list')
        if stdio:
            handles = (w.HANDLE * len(stdio))(*stdio)
            for handle in handles:
                if not _set_handle_info(handle, _HANDLE_FLAG_INHERIT, _HANDLE_FLAG_INHERIT):
                    raise _NativeFailure('stdio_inherit', c.get_last_error(), status='capture_failed')
            _handle_attribute(attributes, _HANDLE_LIST_ATTRIBUTE, handles, 'handle_list')
        yield attributes
    finally:
        _delete_attributes(attributes)


def _signaled(process, milliseconds):
    wait = _wait(process, milliseconds)
    if wait == _WAIT_OBJECT_0:
        return True
    if wait == _WAIT_TIMEOUT:
        return False
    error = c.get_last_error() if wait == _DWORD_ERROR else None
    raise _NativeFailure('wait_process', error)


def _wait_for_exit(process, deadline, capture):
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return LaunchResult('timed_out')
        if capture is None:
            progressed = False
            signaled = _signaled(process, min(50, math.ceil(remaining * 1000)))
        else:
            # Drain everything already written before adding more input. Feeding
            # a fixed chunk per iteration while draining a smaller one would let
            # the stdin pipe fill while the child blocks on a full stdout pipe.
            progressed = False
            while capture.pump(deadline):
                progressed = True
                if time.monotonic() >= deadline:
                    break
            signaled = _signaled(process, 0)
        # A root signal or capture event seen at or after the cutoff is a timeout.
        if time.monotonic() >= deadline:
            return LaunchResult('timed_out')
        if signaled:
            exit_code = w.DWORD()
            _require(_exit_code(process, c.byref(exit_code)), 'exit_code')
            if capture is not None:
                capture.pump(deadline)
            return LaunchResult('exited', exit_code=exit_code.value)
        if capture is not None and not progressed:
            # Sleep only when the pipes had nothing; pending output is read at
            # full speed so polling does not dominate the caller's budget.
            pause = min(_CAPTURE_WAIT_MILLISECONDS / 1000, deadline - time.monotonic())
            if pause > 0:
                time.sleep(pause)


def _drain(job, process):
    deadline = time.monotonic() + _CLEANUP_SECONDS
    info = _BasicAccountingInformation()
    while True:
        _require(_query_job(job, _BASIC_ACCOUNTING_INFORMATION, c.byref(info), c.sizeof(info), None),
                 'job_accounting')
        if info.active_processes == 0 and _signaled(process, 0):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _NativeFailure('cleanup_deadline')
        time.sleep(min(0.01, remaining))


def _stop(job, process, membership_confirmed, errors):
    if not membership_confirmed:
        try:
            _require(_terminate_process(process, 1), 'terminate_process')
        except _NativeFailure as error:
            errors.append(error.error)
    try:
        _require(_terminate_job(job, 1), 'terminate_job')
        _drain(job, process)
    except _NativeFailure as error:
        errors.append(error.error)


def _close(handle, stage, errors):
    if handle and not _close_handle(handle):
        errors.append(LaunchError(stage, c.get_last_error()))


def _close_output(info, field, errors):
    _close(getattr(info, field), 'close_' + field, errors)


_STDOUT = 'stdout'
_STDERR = 'stderr'


class _Capture:
    """Parent-side stdio pipes and the bounded read budget for one launch.

    The child receives the read end of an empty stdin pipe and the write ends
    of the two output pipes. The parent keeps only the read ends, so closing the
    child-side copies after CreateProcessW is what gives the child EOF on stdin
    and what lets the readers report EOF once every holder of a write end is
    gone. Every stream is read only after PeekNamedPipe reports bytes, so no
    read can block past the caller's deadline.

    Exactly filling a budget is allowed. A budget is only called exhausted when
    a further byte is already waiting, which keeps 6144 bytes inside a 6144-byte
    budget a normal exit rather than an overflow.
    """

    def __init__(self, limits, stdin_payload=b''):
        self.limits = limits
        self.buffers = {_STDOUT: bytearray(), _STDERR: bytearray()}
        self.written = 0
        self.live = {_STDOUT: True, _STDERR: True}
        self.readers = {}
        self.child = ()
        self.owned = []
        self.payload = stdin_payload
        self.sent = 0
        self.write_error = None
        self.stdin = None
        self.writer = None
        self.lock = threading.Lock()

    def setup(self):
        stdin_read, stdin_write = self._pipe('stdin')
        self.child = (stdin_read,)
        if self.payload:
            self.stdin = stdin_write
        else:
            # No payload means the child sees EOF as soon as we close our copy.
            self._discard(stdin_write, 'close_stdin_write')
        stdout_read, stdout_write = self._pipe('stdout')
        self.child += (stdout_write,)
        self.readers[_STDOUT] = stdout_read
        stderr_read, stderr_write = self._pipe('stderr')
        self.child += (stderr_write,)
        self.readers[_STDERR] = stderr_read
        return self.child

    def _pipe(self, name):
        read, write = w.HANDLE(), w.HANDLE()
        if not _create_pipe(c.byref(read), c.byref(write), None, 0):
            raise _NativeFailure('pipe_' + name, c.get_last_error())
        self.owned += [(read.value, 'close_' + name + '_read'),
                       (write.value, 'close_' + name + '_write')]
        return read.value, write.value

    def _release(self, handle):
        for index, item in enumerate(self.owned):
            if item[0] == handle:
                del self.owned[index]
                return True
        return False

    def _discard(self, handle, stage):
        self._release(handle)
        if not _close_handle(handle):
            raise _NativeFailure(stage, c.get_last_error())

    def close_child(self, errors):
        stages = ('close_stdin_read', 'close_stdout_write', 'close_stderr_write')
        for handle, stage in zip(self.child, stages):
            if handle and self._release(handle):
                _close(handle, stage, errors)

    def close(self, errors):
        with self.lock:
            handle, self.stdin = self.stdin, None
        if handle is not None:
            self._release(handle)
            if not _close_handle(handle):
                errors.append(LaunchError('close_stdin_write', c.get_last_error()))
        for handle, stage in self.owned:
            _close(handle, stage, errors)
        self.owned = []

    def pump(self, deadline=None):
        """Read one bounded chunk per live stream; return the bytes read.

        One chunk per stream keeps both writers moving together, so neither a
        flooded stdout nor a flooded stderr can starve the other. A caller that
        sees progress should pump again before sleeping.
        """
        read_total = 0
        for name in (_STDOUT, _STDERR):
            if not self.live[name]:
                continue
            if deadline is not None and time.monotonic() >= deadline:
                return read_total
            available = self._available(name, self.readers[name])
            if available is None:
                self.live[name] = False
                continue
            if not available:
                continue
            size = min(available, self._room(name), _PIPE_CHUNK_BYTES)
            read_total += self._read(name, self.readers[name], size)
        return read_total

    def _available(self, name, handle):
        available = w.DWORD()
        if _peek_pipe(handle, None, 0, None, c.byref(available), None):
            return available.value
        error = c.get_last_error()
        if error in _PIPE_CLOSED_ERRORS:
            return None
        raise _NativeFailure('capture_peek_' + name, error, status='capture_failed')

    def _room(self, name):
        stream_left = self.limits.per_stream_bytes - len(self.buffers[name])
        total_left = self.limits.total_bytes - self.written
        if stream_left <= 0:
            raise _NativeFailure('capture_' + name, status='capture_limit')
        if total_left <= 0:
            raise _NativeFailure('capture_total', status='capture_limit')
        return min(stream_left, total_left)

    def _read(self, name, handle, size):
        buffer = c.create_string_buffer(size)
        read = w.DWORD()
        if not _read_pipe(handle, buffer, size, c.byref(read), None):
            raise _NativeFailure('capture_read_' + name, c.get_last_error(),
                                 status='capture_failed')
        self.buffers[name] += buffer.raw[:read.value]
        self.written += read.value
        return read.value

    def start_writer(self):
        """Write the whole payload from a helper thread.

        A synchronous WriteFile on a full pipe blocks until the child reads, and
        no deadline can interrupt it. A child may read in units larger than one
        chunk or write before it finishes reading, so a main-thread writer can
        deadlock against a full output pipe. The writer therefore runs on its own
        thread while the caller keeps draining output.
        """
        if self.stdin is None:
            return
        self.writer = threading.Thread(target=self._write_all, name='gc-stdin-writer', daemon=True)
        self.writer.start()

    def _write_all(self):
        view = memoryview(self.payload)
        try:
            while view:
                size = min(len(view), _STDIN_CHUNK_BYTES)
                buffer = c.create_string_buffer(bytes(view[:size]), size)
                written = w.DWORD()
                if not _write_pipe(self.stdin, buffer, size, c.byref(written), None):
                    self.write_error = 'stdin_write'
                    return
                if written.value != size:
                    self.write_error = 'stdin_short_write'
                    return
                view = view[size:]
                self.sent += size
        finally:
            self._close_stdin_once()

    def _close_stdin_once(self):
        with self.lock:
            handle, self.stdin = self.stdin, None
        if handle is None:
            return
        self._release(handle)
        _close_handle(handle)

    def at_eof(self):
        return not any(self.live.values())

    def final_drain(self):
        """Read what termination left in the pipes and confirm both writers closed."""
        deadline = time.monotonic() + _FINAL_DRAIN_SECONDS
        while not self.at_eof():
            if self.pump(deadline):
                continue
            if self.at_eof():
                return
            if time.monotonic() >= deadline:
                open_stream = next(name for name in (_STDOUT, _STDERR) if self.live[name])
                raise _NativeFailure('capture_eof_' + open_stream, status='cleanup_failed')
            time.sleep(max(0.0, min(_CAPTURE_WAIT_MILLISECONDS / 1000,
                                    deadline - time.monotonic())))


def image_identity(path):
    """Return the NTFS identity tuple of an existing file, or raise OSError.

    This opens the path once. Comparing it with the mapped image narrows, but
    cannot close, the window in which a path is replaced before Windows maps it.
    """
    import msvcrt
    from . import _winstate_native as nt

    with open(path, 'rb') as stream:
        return _file_identity(nt.information(msvcrt.get_osfhandle(stream.fileno())))


def _file_identity(info):
    return info.volume_serial, info.index_high, info.index_low


def _debug_event(pid, tid, deadline):
    """Wait for the creation event, bounded by the caller's deadline."""
    from . import _winstate_native as nt

    event = _DebugEvent()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _NativeFailure('image_deadline', status='timed_out')
        if _wait_debug(c.byref(event), max(1, min(250, math.ceil(remaining * 1000)))):
            return event
        error = c.get_last_error()
        if error != 121:  # ERROR_SEM_TIMEOUT
            raise _NativeFailure('image_wait', error)


def _verify_image(pid, tid, expected, deadline):
    """Return the mapped image identity and detach before any user code runs.

    Windows delivers the creation event before the child executes in user mode.
    The thread stays suspended until the caller resumes it, so detaching here
    does not let the child run ahead of this check.
    """
    from . import _winstate_native as nt

    event = None
    try:
        event = _debug_event(pid, tid, deadline)
        if (event.code != 3 or event.pid != pid or event.tid != tid or not event.image.file):
            raise _NativeFailure('image_event')
        observed = _file_identity(nt.information(event.image.file))
    finally:
        if event is not None and event.code == 3 and event.image.file:
            _close_handle(event.image.file)
        if event is not None:
            if not _continue_debug(event.pid, event.tid, 0x00010002):  # DBG_CONTINUE
                raise _NativeFailure('image_continue', c.get_last_error())
            if not _detach_debug(pid):
                raise _NativeFailure('image_detach', c.get_last_error())
    if expected is not None and observed != expected:
        raise _NativeFailure('image_mismatch', status='image_mismatch')
    return observed


def _create_suspended(executable, command, cwd, environment, job, info, deadline, capture, errors,
                     debug=False):
    stdio = capture.child if capture is not None else None
    try:
        context = _job_attributes(job, stdio) if stdio else _job_attributes(job)
        with context as attributes:
            if time.monotonic() >= deadline:
                return False
            startup = _StartupInfoEx()
            startup.startup.size = c.sizeof(startup)
            startup.attributes = c.addressof(attributes)
            inherit = False
            if stdio:
                startup.startup.flags = _STARTF_USESTDHANDLES
                startup.startup.stdin, startup.startup.stdout, startup.startup.stderr = stdio
                inherit = True
            # Include the job and the stdio allowlist in the creation call, not
            # in a later assignment call.
            flags = _CREATION_FLAGS | _DEBUG_ONLY_THIS_PROCESS if debug else _CREATION_FLAGS
            if not _create_process(executable, command, None, None, inherit, flags,
                                   environment, cwd, c.byref(startup), c.byref(info)):
                error = c.get_last_error()
                info.process = info.thread = None  # Out handles are valid only on success.
                raise _NativeFailure('create_process', error)
        if not info.process or not info.thread:
            raise _NativeFailure('process_information')
        return True
    finally:
        if capture is not None:
            capture.close_child(errors)


def _run_in_job(executable, command, cwd, environment, job, info, deadline, errors, capture,
                expected_image_identity=None):
    membership_confirmed = False
    try:
        if not _create_suspended(executable, command, cwd, environment, job, info, deadline,
                                 capture, errors, debug=expected_image_identity is not None):
            return LaunchResult('timed_out')
        member = w.BOOL()
        _require(_is_process_in_job(info.process, job, c.byref(member)), 'is_process_in_job')
        if not member.value:
            raise _NativeFailure('job_membership')
        membership_confirmed = True
        if time.monotonic() >= deadline:
            return LaunchResult('timed_out')
        count = _resume_thread(info.thread)
        if count == _DWORD_ERROR:
            raise _NativeFailure('resume_thread', c.get_last_error())
        if count != 1:
            raise _NativeFailure('unexpected_suspend_count')
        if expected_image_identity is not None:
            # Windows queues the creation event only after the initial thread is
            # resumed, and still delivers it before the child executes user code.
            _verify_image(info.pid, info.tid, expected_image_identity, deadline)
        if capture is not None:
            capture.start_writer()
        return _wait_for_exit(info.process, deadline, capture)
    finally:
        if info.process:
            _stop(job, info.process, membership_confirmed, errors)


def _launch(executable, command_line, cwd, entries, deadline, info, errors, capture,
            memory_limit_bytes, expected_image_identity=None):
    if time.monotonic() >= deadline:
        return LaunchResult('timed_out')
    environment = _environment(entries)
    command = c.create_unicode_buffer(command_line)
    job = None
    try:
        job = _create_job(None, None)
        _require(job, 'create_job')
        limits = _ExtendedLimitInformation()
        limits.basic.flags = _KILL_ON_JOB_CLOSE
        if memory_limit_bytes:
            # Without the flag Windows stores the value but never enforces it.
            limits.basic.flags |= _JOB_OBJECT_LIMIT_PROCESS_MEMORY
            limits.process_memory_limit = memory_limit_bytes
        _require(_set_job(job, _EXTENDED_LIMIT_INFORMATION, c.byref(limits), c.sizeof(limits)),
                 'job_limits')
        return _run_in_job(executable, command, cwd, environment, job, info, deadline, errors,
                           capture, expected_image_identity)
    finally:
        _close(job, 'close_job', errors)


def run(executable, command_line, cwd, entries, deadline, capture, memory_limit_bytes=None,
        stdin_payload=b'', expected_image_identity=None):
    errors = []
    info = _ProcessInformation()
    state = None
    try:
        with ExitStack() as handles:
            handles.callback(_close_output, info, 'process', errors)
            handles.callback(_close_output, info, 'thread', errors)
            if capture is not None:
                state = _Capture(capture, stdin_payload)
                handles.callback(state.close, errors)
            try:
                if state is not None:
                    state.setup()
                result = _launch(executable, command_line, cwd, entries, deadline, info, errors,
                                 state, memory_limit_bytes, expected_image_identity)
            except _NativeFailure as error:
                result = LaunchResult(error.status, error=error.error)
            if state is not None:
                # Covers the paths that return before CreateProcessW, where the
                # child-side writers would otherwise keep the readers from EOF.
                state.close_child(errors)
                if not errors and result.status in ('exited', 'timed_out'):
                    try:
                        state.final_drain()
                    except _NativeFailure as error:
                        if error.status == 'cleanup_failed':
                            errors.append(error.error)
                        elif result.status == 'exited':
                            result = LaunchResult(error.status, error=error.error)
                result = replace(result, stdout=bytes(state.buffers[_STDOUT]),
                                 stderr=bytes(state.buffers[_STDERR]))
                if state.writer is not None:
                    state.writer.join(1.0)
                    if state.writer.is_alive():
                        errors.append(LaunchError('stdin_writer'))
                    elif state.write_error is not None and state.sent != len(state.payload):
                        if result.status == 'exited':
                            result = LaunchResult('capture_failed', error=LaunchError(state.write_error))
                        else:
                            errors.append(LaunchError(state.write_error))
    except KeyboardInterrupt as error:
        for item in errors:
            error.add_note(f'launch cleanup: {item.stage} (Win32 error {item.winerror})')
        raise
    if errors:
        primary = LaunchError('deadline') if result.status == 'timed_out' else result.error
        result = LaunchResult('cleanup_failed', None, primary, tuple(errors))
    return _limited(result, memory_limit_bytes)


def _limited(result, memory_limit_bytes):
    if memory_limit_bytes is None:
        return result
    return LimitedLaunchResult(result.status, result.exit_code, result.error,
                               result.cleanup_errors, result.stdout, result.stderr,
                               process_memory_limit_bytes=memory_limit_bytes)