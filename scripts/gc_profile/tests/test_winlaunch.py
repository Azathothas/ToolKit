from contextlib import contextmanager
import ctypes as c
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).absolute().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).absolute().parent))


class LaunchInputs(unittest.TestCase):
    def test_invalid_launch_never_enters_windows(self):
        from gcprofile.winlaunch import run_job

        original = dict(executable=r'C:\fixture\python.exe', argv=[r'C:\fixture\python.exe'],
                        cwd=r'C:\fixture', env={}, timeout=1)
        cases = {
            'executable': [{'executable': 'python.exe'}, {'executable': r'C:python.exe'},
                           {'executable': r'\\host\share\python.exe'},
                           {'executable': r'\\?\C:\fixture\python.exe'},
                           {'executable': r'C:\fixture\worker.cmd'}],
            'argv': [{'argv': []}, {'argv': original['executable']},
                     {'argv': [r'C:\other\python.exe']},
                     {'argv': [original['executable'], 'nul\0argument']},
                     {'argv': [original['executable'], '🌱' * 17000]}],
            'cwd': [{'cwd': 'fixture'}, {'cwd': r'\fixture'}, {'cwd': r'\\host\share'}],
            'environment': [{'env': None}, {'env': {'A=B': 'x'}}, {'env': {'A': 'x\0B=y'}},
                            {'env': {'A': '🌱' * 17000}}],
            'timeout': [{'timeout': value} for value in (False, 0, -1, 61, float('inf'), float('nan'))],
        }
        for stage, changes in cases.items():
            for override in changes:
                with self.subTest(stage=stage, field=next(iter(override))):
                    result = run_job(**(original | override))
                    self.assertEqual((result.status, result.error.stage), ('invalid_input', stage))
                    self.assertIsNone(result.exit_code)
                    self.assertIsNone(result.error.winerror)
                    self.assertEqual(result.cleanup_errors, ())

    @unittest.skipIf(os.name == 'nt', 'non-Windows refusal')
    def test_non_windows_has_no_process_fallback(self):
        from gcprofile.winlaunch import run_job

        result = run_job(executable=r'C:\fixture\python.exe', argv=[r'C:\fixture\python.exe'],
                         cwd=r'C:\fixture', env={}, timeout=1)
        self.assertEqual((result.status, result.error.stage), ('unsupported', 'platform'))


WORKER = r'''
import _thread
import _winapi
import ctypes as c
from ctypes import wintypes as w
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread
import time


def publish(name, data):
    pending = Path(name + '.tmp')
    pending.write_text(json.dumps(data), encoding='utf-8')
    pending.replace(name)
    # Windows can expose the destination while the rename still holds it open.
    Path(name + '.ready').touch(exist_ok=False)


def await_marker(name):
    deadline = time.monotonic() + 15
    while not Path(name).is_file():
        if time.monotonic() >= deadline:
            raise TimeoutError(name)
        time.sleep(0.01)


def raw_environment():
    kernel = c.WinDLL('kernel32', use_last_error=True)
    get = kernel.GetEnvironmentStringsW
    get.restype = c.c_void_p
    free = kernel.FreeEnvironmentStringsW
    free.argtypes = [c.c_void_p]
    block = get()
    if not block:
        raise c.WinError(c.get_last_error())
    try:
        cursor = block
        entries = []
        while entry := c.wstring_at(cursor):
            entries.append(entry)
            cursor += len(entry.encode('utf-16-le')) + 2
        return entries
    finally:
        if not free(block):
            raise c.WinError(c.get_last_error())


def same_file_handle(handle, path):
    get = c.WinDLL('kernel32', use_last_error=True).GetFinalPathNameByHandleW
    get.argtypes = [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD]
    get.restype = w.DWORD
    buffer = c.create_unicode_buffer(1024)
    size = get(handle, buffer, len(buffer), 0)
    return 0 < size < len(buffer) and buffer.value == '\\\\?\\' + path


mode, *args = sys.argv[1:]
if mode == 'probe':
    handle, *sample = args
    expected = json.loads(Path('expected.json').read_text(encoding='utf-8'))
    kernel = c.WinDLL('kernel32', use_last_error=True)
    get_std = kernel.GetStdHandle
    get_std.argtypes = [w.DWORD]
    get_std.restype = w.HANDLE
    invalid = c.c_void_p(-1).value
    publish('probe.json', {
        'argv': sample, 'cwd': os.getcwd(), 'image': sys.executable,
        'environment_exact': sorted(raw_environment()) == sorted(expected),
        'inherited_canary': same_file_handle(int(handle), str(Path('handle-canary').absolute())),
        'has_stdio': any(get_std(kind) not in (None, invalid) for kind in (-10, -11, -12)),
    })
    raise SystemExit(259)

if mode == 'canary':
    publish('child-ran.json', os.getpid())
    raise SystemExit(0)

if mode == 'leaf':
    publish('leaf.json', os.getpid())
    time.sleep(20)
    raise SystemExit(0)

if mode == 'capture_probe':
    assert sys.stdin.buffer.read(1) == b''
    assert not same_file_handle(int(args[0]), str(Path('handle-canary').absolute()))
    assert not same_file_handle(int(args[1]), str(Path('unrelated-stdio').absolute()))
    os.write(1, b'out\x00\xff\r\n')
    os.write(2, b'err\x00\xfe\r\n')
    c.WinDLL('kernel32').ExitProcess(c.c_uint32(0x80000007))

if mode == 'capture_exact':
    os.write(1, b'A' * int(args[0]))
    os.write(2, b'B' * int(args[1]))
    raise SystemExit(259)

if mode == 'capture_flood':
    for fd, data in ((1, b'A'), (2, b'B')):
        os.write(fd, data * 512)
    def flood(fd, data):
        for _ in range(64):
            os.write(fd, data * 16384)
    threads = (Thread(target=flood, args=(1, b'A')), Thread(target=flood, args=(2, b'B')))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    raise SystemExit(0)

if mode == 'capture_leaf':
    os.write(1, b'leaf out\x00')
    os.write(2, b'leaf err\xff')
    publish('leaf.json', os.getpid())
    time.sleep(20)
    raise SystemExit(0)

exe = sys.executable
command = [exe, '-I', '-B', '-S', str(Path(__file__).absolute())]
if mode in ('tree', 'root_exits', 'breakaway'):
    if mode == 'breakaway':
        try:
            with subprocess.Popen(command + ['canary'], executable=exe, env=dict(os.environ),
                                  cwd=os.getcwd(), creationflags=_winapi.CREATE_NO_WINDOW
                                  | _winapi.CREATE_BREAKAWAY_FROM_JOB) as escaped:
                escaped.wait(timeout=5)
        except OSError as error:
            publish('breakaway.json', error.winerror)
        else:
            publish('breakaway.json', None)
    else:
        capture_tree = bool(args)
        streams = dict(stdout=sys.stdout, stderr=sys.stderr) if capture_tree else {}
        if capture_tree:
            os.write(1, b'root out\x00')
            os.write(2, b'root err\xff')
        with subprocess.Popen(command + ['capture_leaf' if capture_tree else 'leaf'], executable=exe,
                              env=dict(os.environ), cwd=os.getcwd(),
                              creationflags=_winapi.CREATE_NO_WINDOW, **streams) as leaf:
            publish('root.json', os.getpid())
            if mode == 'root_exits':
                await_marker('proceed')
                os._exit(7)
            leaf.wait(timeout=22)
    raise SystemExit(0)

root, timeout, work, *capture = args
sys.path.insert(0, root)
from gcprofile import _winlaunch_native, winlaunch
capture_options = {'capture': winlaunch.CaptureLimits()} if capture else {}

if mode == 'pause_after_create':
    create = _winlaunch_native._create_process

    def pause(*args):
        result = create(*args)
        if result:
            publish('created.json', args[-1]._obj.pid)
            time.sleep(15)
        return result

    _winlaunch_native._create_process = pause
elif mode == 'interrupt':
    def interrupt():
        await_marker('proceed')
        _thread.interrupt_main()

    Thread(target=interrupt, daemon=True).start()

try:
    child_args = [work, 'capture'] if capture and work in ('tree', 'root_exits') else [work]
    launched = winlaunch.run_job(executable=exe, argv=command + child_args, cwd=os.getcwd(),
                                 env=dict(os.environ), timeout=float(timeout), **capture_options)
except KeyboardInterrupt:
    raise SystemExit(130)
else:
    result = asdict(launched)
    for stream in ('stdout', 'stderr'):
        data = result.pop(stream, None)
        if capture:
            result[stream] = data.hex()
    publish('result.json', result)
'''


@unittest.skipUnless(os.name == 'nt', 'requires native Windows Job Objects')
class WindowsJob(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        staged = tempfile.TemporaryDirectory(prefix='winlaunch runtime 雪 ', dir=ROOT)
        cls.addClassCleanup(staged.cleanup)
        target = Path(staged.name)
        source = Path(sys._base_executable)
        cls.python = str(target / 'python.exe')
        shutil.copyfile(source, cls.python)
        base = Path(sys.base_prefix)
        for pattern in ('python*.dll', 'vcruntime*.dll'):
            for dll in base.glob(pattern):
                shutil.copyfile(dll, target / dll.name)
        shutil.copytree(base / 'Lib', target / 'Lib', ignore=shutil.ignore_patterns(
            '__pycache__', 'site-packages', 'test', 'ensurepip', 'idlelib', 'tkinter', 'turtledemo'))
        modules = target / 'DLLs'
        modules.mkdir()
        for pattern in ('_ctypes.pyd', 'libffi*.dll'):
            for dll in (base / 'DLLs').glob(pattern):
                shutil.copyfile(dll, modules / dll.name)
        (target / 'python._pth').write_text('Lib\nDLLs\n', encoding='ascii')

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='winlaunch case 雪 ', dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        worker = self.work / 'worker.py'
        worker.write_text(WORKER, encoding='utf-8')
        self.command = [self.python, '-I', '-B', '-S', str(worker)]
        self.env = {'SystemRoot': os.environ['SystemRoot'], 'TEMP': str(self.work),
                    'TMP': str(self.work), 'PrivateCase': '雪🌱=literal', 'EMPTY': ''}

    def run_job(self, *args, **overrides):
        from gcprofile.winlaunch import run_job

        call = dict(executable=self.python, argv=self.command + list(args), cwd=self.work,
                    env=self.env, timeout=5)
        return run_job(**(call | overrides))

    def wrapper(self, mode, workload, timeout, *, capture=False):
        args = [mode, str(ROOT), str(timeout), workload]
        if capture:
            args.append('capture')
        process = subprocess.Popen(
            self.command + args,
            executable=self.python, cwd=self.work, env=self.env,
            creationflags=subprocess.CREATE_NO_WINDOW)
        self.addCleanup(self.stop_wrapper, process)
        return process

    @staticmethod
    def stop_wrapper(process):
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)

    def read(self, name):
        return json.loads((self.work / name).read_text(encoding='utf-8'))

    def pid_handle(self, name, wrapper):
        import _winapi

        deadline = time.monotonic() + 8
        while not (self.work / (name + '.ready')).is_file():
            if time.monotonic() >= deadline or wrapper.poll() is not None:
                result = self.read('result.json') if (self.work / 'result.json.ready').is_file() else None
                self.fail(f'{name} not published: wrapper exit={wrapper.poll()} result={result}')
            time.sleep(0.01)
        handle = self.open_fixture_process(self.read(name))
        self.assertEqual(_winapi.WaitForSingleObject(handle, 0), _winapi.WAIT_TIMEOUT, name)
        return handle

    def open_fixture_process(self, pid):
        import _winapi

        handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE | 1, False, pid)  # PROCESS_TERMINATE
        self.addCleanup(self.close_fixture_process, handle)
        return handle

    @staticmethod
    def close_fixture_process(handle):
        import _winapi

        try:
            if _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT:
                _winapi.TerminateProcess(handle, 1)
                if _winapi.WaitForSingleObject(handle, 5000) != _winapi.WAIT_OBJECT_0:
                    raise TimeoutError('fixture process did not terminate')
        finally:
            _winapi.CloseHandle(handle)

    def assert_stopped(self, *handles, milliseconds=0):
        import _winapi

        for handle in handles:
            self.assertEqual(_winapi.WaitForSingleObject(handle, milliseconds), _winapi.WAIT_OBJECT_0)

    def test_exact_argv_environment_cwd_and_no_inherited_handles(self):
        import msvcrt

        (self.work / 'expected.json').write_text(json.dumps([
            f'{name}={value}' for name, value in self.env.items()
        ]), encoding='utf-8')
        sample = ['', 'x y', 'tabs\tand\nnewlines', '雪🌱', 'first""second', 'last \\',
                  '"quoted"', r'a\\\"b', '--', '%TEMP%', '$env:USERPROFILE', 'a&b|c']
        with (self.work / 'handle-canary').open('wb') as stream:
            handle = msvcrt.get_osfhandle(stream.fileno())
            os.set_handle_inheritable(handle, True)
            self.assertTrue(os.get_handle_inheritable(handle))
            with patch.dict(os.environ, GCPROFILE_TEST_AMBIENT='fixture only'):
                result = self.run_job('probe', str(handle), *sample)
        self.assertEqual((result.status, result.exit_code), ('exited', 259), result)
        self.assertIsNone(result.error)
        self.assertEqual(result.cleanup_errors, ())
        self.assertEqual(self.read('probe.json'), {
            'argv': sample, 'cwd': str(self.work), 'image': self.python, 'environment_exact': True,
            'inherited_canary': False, 'has_stdio': False,
        })

    def test_case_insensitive_duplicate_env_refused(self):
        result = self.run_job('canary', env=self.env | {'privatecase': 'second value'})
        self.assertEqual((result.status, result.error.stage), ('invalid_input', 'environment'))
        self.assertFalse((self.work / 'child-ran.json').exists())

    def test_failed_create_does_not_search_for_a_matching_exe(self):
        absent = str(self.work / 'python.exe')
        elsewhere = str(Path(self.python).parent)
        before = time.monotonic()
        with patch.dict(os.environ, PATH=elsewhere):
            result = self.run_job(executable=absent, argv=[absent, *self.command[1:], 'canary'],
                                  env=self.env | {'PATH': elsewhere}, timeout=1)
        self.assertLess(time.monotonic() - before, 2)
        self.assertEqual((result.status, result.error.stage, result.error.winerror),
                         ('failed', 'create_process', 2))
        self.assertIsNone(result.exit_code)
        self.assertEqual(result.cleanup_errors, ())
        self.assertFalse((self.work / 'child-ran.json').exists())

    def test_child_cannot_request_breakaway(self):
        result = self.run_job('breakaway')
        self.assertEqual((result.status, result.exit_code), ('exited', 0), result)
        self.assertEqual(self.read('breakaway.json'), 5)
        self.assertFalse((self.work / 'child-ran.json').exists())

    def test_deadline_stops_running_child_and_grandchild(self):
        before = time.monotonic()
        wrapper = self.wrapper('wrap', 'tree', 2.5)
        child = self.pid_handle('root.json', wrapper)
        grandchild = self.pid_handle('leaf.json', wrapper)
        self.assertEqual(wrapper.wait(timeout=5), 0)
        self.assertLess(time.monotonic() - before, 5)
        self.assertEqual(self.read('result.json'), {
            'status': 'timed_out', 'exit_code': None, 'error': None, 'cleanup_errors': [],
        })
        self.assert_stopped(child, grandchild)

    def test_normal_root_exit_still_stops_running_grandchild(self):
        wrapper = self.wrapper('wrap', 'root_exits', 15)
        child = self.pid_handle('root.json', wrapper)
        grandchild = self.pid_handle('leaf.json', wrapper)
        (self.work / 'proceed').touch()
        self.assertEqual(wrapper.wait(timeout=5), 0)
        self.assertEqual(self.read('result.json')['exit_code'], 7)
        self.assertEqual(self.read('result.json')['status'], 'exited')
        self.assert_stopped(child, grandchild)

    def test_terminate_wrapper_stops_running_child_and_grandchild(self):
        wrapper = self.wrapper('wrap', 'tree', 20)
        child = self.pid_handle('root.json', wrapper)
        grandchild = self.pid_handle('leaf.json', wrapper)
        wrapper.kill()
        self.assertNotEqual(wrapper.wait(timeout=5), 0)
        self.assertFalse((self.work / 'result.json').exists())
        self.assert_stopped(child, grandchild, milliseconds=2000)

    def test_terminate_wrapper_before_membership_check_stops_suspended_child(self):
        wrapper = self.wrapper('pause_after_create', 'canary', 20)
        child = self.pid_handle('created.json', wrapper)
        self.assertFalse((self.work / 'child-ran.json').exists())
        wrapper.kill()
        self.assertNotEqual(wrapper.wait(timeout=5), 0)
        self.assert_stopped(child, milliseconds=2000)
        self.assertFalse((self.work / 'child-ran.json').exists())

    def test_interrupt_stops_running_child_and_grandchild(self):
        wrapper = self.wrapper('interrupt', 'tree', 20)
        child = self.pid_handle('root.json', wrapper)
        grandchild = self.pid_handle('leaf.json', wrapper)
        (self.work / 'proceed').touch()
        self.assertEqual(wrapper.wait(timeout=5), 130)
        self.assert_stopped(child, grandchild)

    def test_unsupported_job_attribute_refuses_without_creating_a_process(self):
        from gcprofile import _winlaunch_native as native

        update = native._set_attribute
        observed = []

        def watch_update(*args):
            success = update(*args)
            if not success:
                observed.append(c.get_last_error())
            return success

        before = time.monotonic()
        with patch.object(native, '_JOB_LIST_ATTRIBUTE', 0x0002ffff), \
                patch.object(native, '_set_attribute', watch_update), \
                patch.object(native, '_create_process', wraps=native._create_process) as create:
            result = self.run_job('canary', timeout=1)
        self.assertEqual((result.status, result.error.stage), ('unsupported', 'job_list'))
        self.assertEqual(observed, [result.error.winerror])
        self.assertEqual(create.call_count, 0)
        self.assertLess(time.monotonic() - before, 2)
        self.assertFalse((self.work / 'child-ran.json').exists())

    def test_invalid_assignment_is_a_single_atomic_create_failure(self):
        from gcprofile import _winlaunch_native as native

        attributes = native._job_attributes
        before = time.monotonic()
        with patch.object(native, '_job_attributes', lambda job: attributes(None)), \
                patch.object(native, '_create_process', wraps=native._create_process) as create:
            result = self.run_job('canary', timeout=1)
        self.assertEqual((result.status, result.error.stage, result.error.winerror),
                         ('failed', 'create_process', 6))
        self.assertEqual(create.call_count, 1)
        self.assertLess(time.monotonic() - before, 2)
        self.assertEqual(result.cleanup_errors, ())
        self.assertFalse((self.work / 'child-ran.json').exists())

    @contextmanager
    def watch_suspended_child(self, *, create=None):
        from gcprofile import _winlaunch_native as native

        handles = []
        if create is None:
            create = native._create_process

        def watch(*args):
            result = create(*args)
            if result:
                handles.append(self.open_fixture_process(args[-1]._obj.pid))
            return result

        with patch.object(native, '_create_process', watch):
            yield handles
        self.assertEqual(len(handles), 1)

    def test_wrong_job_membership_stops_suspended_child_without_work(self):
        from gcprofile import _winlaunch_native as native

        create = native._create_process

        def create_without_job_attribute(*args):
            call = list(args)
            startup = call[-2]._obj.startup
            startup.size = c.sizeof(startup)
            call[5] &= ~native._EXTENDED_STARTUPINFO_PRESENT
            return create(*call)

        with self.watch_suspended_child(create=create_without_job_attribute) as handles:
            result = self.run_job('canary')
        self.assertEqual((result.status, result.error.stage, result.error.winerror),
                         ('failed', 'job_membership', None))
        self.assertEqual(result.cleanup_errors, ())
        self.assert_stopped(*handles)
        self.assertFalse((self.work / 'child-ran.json').exists())

    def test_failed_resume_stops_suspended_child_and_preserves_error(self):
        from gcprofile import _winlaunch_native as native

        resume = native._resume_thread
        with self.watch_suspended_child() as handles, \
                patch.object(native, '_resume_thread', lambda thread: resume(None)):
            result = self.run_job('canary')
        self.assertEqual((result.status, result.error.stage, result.error.winerror),
                         ('failed', 'resume_thread', 6))
        self.assertEqual(result.cleanup_errors, ())
        self.assert_stopped(*handles)
        self.assertFalse((self.work / 'child-ran.json').exists())

    def test_failed_job_termination_reports_cleanup_error_and_closes_job(self):
        from gcprofile import _winlaunch_native as native

        resume = native._resume_thread
        terminate = native._terminate_job
        with self.watch_suspended_child() as handles, \
                patch.object(native, '_resume_thread', lambda thread: resume(None)), \
                patch.object(native, '_terminate_job', lambda job, code: terminate(None, code)):
            result = self.run_job('canary')
        self.assertEqual((result.status, result.error.stage, result.error.winerror),
                         ('cleanup_failed', 'resume_thread', 6))
        self.assertEqual([(error.stage, error.winerror) for error in result.cleanup_errors],
                         [('terminate_job', 6)])
        self.assert_stopped(*handles, milliseconds=2000)
        self.assertFalse((self.work / 'child-ran.json').exists())

    def test_capture_exact_allowlist_eof_bytes_and_uint32_exit(self):
        import msvcrt
        from ctypes import wintypes as w
        from gcprofile import _winlaunch_native as native, winlaunch

        kernel = c.WinDLL('kernel32', use_last_error=True)
        get_std = kernel.GetStdHandle
        get_std.argtypes = [w.DWORD]
        get_std.restype = w.HANDLE
        set_std = kernel.SetStdHandle
        set_std.argtypes = [w.DWORD, w.HANDLE]
        set_std.restype = w.BOOL
        get_info = kernel.GetHandleInformation
        get_info.argtypes = [w.HANDLE, c.POINTER(w.DWORD)]
        get_info.restype = w.BOOL
        create, set_attribute = native._create_process, native._set_attribute
        attributes = {}
        calls = []

        def watch_attribute(pointer, flags, kind, value, size, previous, returned):
            attributes[kind] = tuple(c.cast(value, c.POINTER(w.HANDLE * (size // c.sizeof(w.HANDLE)))).contents)
            return set_attribute(pointer, flags, kind, value, size, previous, returned)

        def watch_create(*args):
            startup = args[-2]._obj.startup
            stdio = (startup.stdin, startup.stdout, startup.stderr)
            calls.append((args[4], startup.flags, stdio, dict(attributes),
                          [os.get_handle_inheritable(handle) for handle in stdio],
                          os.get_handle_inheritable(attributes[0x0002000d][0])))
            return create(*args)

        with (self.work / 'handle-canary').open('wb') as outside, \
                (self.work / 'unrelated-stdio').open('wb') as parent_std:
            canary = msvcrt.get_osfhandle(outside.fileno())
            other = msvcrt.get_osfhandle(parent_std.fileno())
            for handle in (canary, other):
                os.set_handle_inheritable(handle, True)
            previous = [(kind, get_std(kind)) for kind in (-10, -11, -12)]
            try:
                for kind, _ in previous:
                    self.assertTrue(set_std(kind, other), c.get_last_error())
                with patch.object(native, '_create_process', watch_create), \
                        patch.object(native, '_set_attribute', watch_attribute):
                    result = self.run_job('capture_probe', str(canary), str(other),
                                          capture=winlaunch.CaptureLimits())
            finally:
                for kind, handle in previous:
                    self.assertTrue(set_std(kind, handle), c.get_last_error())
        self.assertEqual((result.status, result.exit_code), ('exited', 0x80000007), result)
        self.assertEqual((result.stdout, result.stderr), (b'out\x00\xff\r\n', b'err\x00\xfe\r\n'))
        self.assertEqual(len(calls), 1)
        inherit, flags, stdio, lists, inheritable, job_inheritable = calls[0]
        self.assertTrue(inherit)
        self.assertEqual(flags, 0x100)  # STARTF_USESTDHANDLES
        self.assertEqual(set(lists), {0x00020002, 0x0002000d})
        self.assertEqual(lists[0x00020002], stdio)
        self.assertEqual(len(set(stdio)), 3)
        self.assertTrue(set(stdio).isdisjoint({canary, other, *lists[0x0002000d]}))
        self.assertEqual(inheritable, [True, True, True])
        self.assertFalse(job_inheritable)
        for handle in stdio:
            with self.assertRaises(OSError) as error:
                if not get_info(handle, c.byref(w.DWORD())):
                    raise c.WinError(c.get_last_error())
            self.assertEqual(error.exception.winerror, 6)

    def test_capture_exactly_at_both_limits_exits_normally(self):
        from gcprofile.winlaunch import CaptureLimits

        result = self.run_job('capture_exact', '6144', '6144',
                              capture=CaptureLimits(per_stream_bytes=6144, total_bytes=12288))
        self.assertEqual((result.status, result.exit_code), ('exited', 259), result)
        self.assertEqual((result.stdout, result.stderr), (b'A' * 6144, b'B' * 6144))

    def test_capture_simultaneous_flood_hits_aggregate_limit(self):
        from gcprofile.winlaunch import CaptureLimits

        before = time.monotonic()
        result = self.run_job('capture_flood', capture=CaptureLimits(per_stream_bytes=65536, total_bytes=32768),
                              timeout=2)
        self.assertLess(time.monotonic() - before, 3)
        self.assertEqual((result.status, result.exit_code, result.error.stage),
                         ('capture_limit', None, 'capture_total'))
        self.assertEqual(len(result.stdout) + len(result.stderr), 32768)
        self.assertTrue(result.stdout and result.stderr)
        self.assertEqual((set(result.stdout), set(result.stderr)), ({65}, {66}))
        self.assertEqual(result.cleanup_errors, ())

    def test_capture_limit_in_final_drain_does_not_report_exit(self):
        from gcprofile import _winlaunch_native as native
        from gcprofile.winlaunch import CaptureLimits

        wait, waited = native._wait, []

        def signal_before_first_pump(handle, milliseconds):
            if not waited:
                waited.append(True)
                return wait(handle, 1000)
            return wait(handle, milliseconds)

        with patch.object(native, '_wait', signal_before_first_pump):
            result = self.run_job('capture_exact', '512', '16',
                                  capture=CaptureLimits(per_stream_bytes=128, total_bytes=1024))
        self.assertEqual((result.status, result.exit_code, result.error.stage),
                         ('capture_limit', None, 'capture_stdout'))
        self.assertEqual(result.stdout, b'A' * 128)
        self.assertLessEqual(len(result.stderr), 128)
        self.assertEqual(result.cleanup_errors, ())

    def test_capture_bounded_timeout_with_descendant_writers(self):
        before = time.monotonic()
        wrapper = self.wrapper('wrap', 'tree', 2.5, capture=True)
        child = self.pid_handle('root.json', wrapper)
        grandchild = self.pid_handle('leaf.json', wrapper)
        self.assertEqual(wrapper.wait(timeout=5), 0)
        self.assertLess(time.monotonic() - before, 5)
        result = self.read('result.json')
        self.assertEqual((result['status'], result['exit_code']), ('timed_out', None), result)
        self.assertEqual(result['cleanup_errors'], [])
        self.assertEqual(bytes.fromhex(result['stdout']), b'root out\x00leaf out\x00')
        self.assertEqual(bytes.fromhex(result['stderr']), b'root err\xffleaf err\xff')
        self.assert_stopped(child, grandchild)

    def test_capture_root_exit_kills_descendant_holding_both_writes(self):
        wrapper = self.wrapper('wrap', 'root_exits', 15, capture=True)
        child = self.pid_handle('root.json', wrapper)
        grandchild = self.pid_handle('leaf.json', wrapper)
        (self.work / 'proceed').touch()
        self.assertEqual(wrapper.wait(timeout=5), 0)
        result = self.read('result.json')
        self.assertEqual((result['status'], result['exit_code']), ('exited', 7), result)
        self.assertEqual(bytes.fromhex(result['stdout']), b'root out\x00leaf out\x00')
        self.assertEqual(bytes.fromhex(result['stderr']), b'root err\xffleaf err\xff')
        self.assert_stopped(child, grandchild)

    def test_capture_interrupt_and_owner_death_stop_tree(self):
        for mode in ('interrupt', 'kill'):
            with self.subTest(mode=mode):
                wrapper = self.wrapper(mode, 'tree', 20, capture=True)
                child = self.pid_handle('root.json', wrapper)
                grandchild = self.pid_handle('leaf.json', wrapper)
                if mode == 'interrupt':
                    (self.work / 'proceed').touch()
                    self.assertEqual(wrapper.wait(timeout=5), 130)
                    (self.work / 'proceed').unlink()
                else:
                    wrapper.kill()
                    self.assertNotEqual(wrapper.wait(timeout=5), 0)
                self.assert_stopped(child, grandchild, milliseconds=2000)
                self.assertFalse((self.work / 'result.json').exists())
                for name in ('root.json', 'root.json.ready', 'leaf.json', 'leaf.json.ready'):
                    (self.work / name).unlink()

    def test_signal_observed_after_deadline_is_timeout(self):
        from gcprofile import _winlaunch_native as native, winlaunch

        real_wait = native._wait
        for capture in (None, winlaunch.CaptureLimits()):
            with self.subTest(capture=capture):
                observed = []

                def late_wait(handle, milliseconds):
                    if observed:
                        return real_wait(handle, milliseconds)
                    outcome = real_wait(handle, 1000)
                    observed.append(outcome)
                    time.sleep(0.6)
                    return outcome

                with patch.object(native, '_wait', late_wait):
                    result = self.run_job('capture_exact' if capture else 'canary', '5', '7',
                                          timeout=0.5, capture=capture)
                self.assertEqual(observed, [0])
                self.assertEqual((result.status, result.exit_code, result.cleanup_errors),
                                 ('timed_out', None, ()))

    def test_capture_native_read_failure_stops_child_and_preserves_stage(self):
        from gcprofile import _winlaunch_native as native
        from gcprofile.winlaunch import CaptureLimits

        read = native._read_pipe
        with self.watch_suspended_child() as handles, \
                patch.object(native, '_read_pipe', lambda handle, *args: read(None, *args)):
            result = self.run_job('capture_exact', '100', '0', capture=CaptureLimits())
        self.assertEqual((result.status, result.exit_code, result.error.stage, result.error.winerror),
                         ('capture_failed', None, 'capture_read_stdout', 6))
        self.assertEqual(result.cleanup_errors, ())
        self.assert_stopped(*handles)

    def test_capture_unconfirmed_job_cleanup_discards_bytes_and_exit_code(self):
        from gcprofile import _winlaunch_native as native
        from gcprofile.winlaunch import CaptureLimits

        query = native._query_job
        # A NULL hJob means "the calling process's job" and succeeds; an invalid
        # handle is what actually forces the accounting query to fail.
        invalid = c.c_void_p(-1)
        with self.watch_suspended_child() as handles, \
                patch.object(native, '_query_job', lambda job, *args: query(invalid, *args)):
            result = self.run_job('capture_exact', '20', '15', capture=CaptureLimits())
        self.assertEqual((result.status, result.exit_code, result.stdout, result.stderr),
                         ('cleanup_failed', None, b'', b''))
        self.assertEqual([(error.stage, error.winerror) for error in result.cleanup_errors],
                         [('job_accounting', 6)])
        self.assert_stopped(*handles)


class StdinAndMemory(unittest.TestCase):
    """Controls for the bounded stdin payload and the Job Object memory cap."""

    def setUp(self):
        import gcprofile.winlaunch as winlaunch

        self.winlaunch = winlaunch
        temp = tempfile.TemporaryDirectory(prefix='winlaunch stdin 雪 ', dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.python = sys.executable
        self.env = {'SystemRoot': os.environ['SystemRoot']}

    def run_job(self, code, **overrides):
        call = dict(executable=self.python, argv=[self.python, '-I', '-B', '-S', '-c', code],
                    cwd=self.work, env=self.env, timeout=30)
        return self.winlaunch.run_job(**(call | overrides))

    def test_payload_is_delivered_exactly_and_an_absent_payload_is_eof(self):
        import hashlib

        reader = ('import hashlib, sys\n'
                  'data = sys.stdin.buffer.read()\n'
                  'sys.stdout.write(str(len(data)) + ":" + hashlib.sha256(data).hexdigest())\n')
        payload = b'request-frame' * 1000
        result = self.run_job(reader, capture=self.winlaunch.CaptureLimits(), stdin_payload=payload)
        self.assertEqual((result.status, result.exit_code), ('exited', 0))
        self.assertEqual(result.stdout.decode(), f'{len(payload)}:{hashlib.sha256(payload).hexdigest()}')
        empty = self.run_job(reader, capture=self.winlaunch.CaptureLimits())
        self.assertEqual(empty.stdout, b'0:' + hashlib.sha256(b'').hexdigest().encode())

    def test_a_child_that_echoes_while_reading_cannot_deadlock_the_payload(self):
        echo = ('import sys\n'
                'while True:\n'
                '    chunk = sys.stdin.buffer.read(32768)\n'
                '    if not chunk:\n'
                '        break\n'
                '    sys.stdout.buffer.write(chunk)\n'
                '    sys.stdout.buffer.flush()\n')
        payload = bytes(range(256)) * 4800
        limits = self.winlaunch.CaptureLimits(per_stream_bytes=len(payload) + 1, total_bytes=2 * len(payload) + 2)
        result = self.run_job(echo, capture=limits, stdin_payload=payload)
        self.assertEqual((result.status, result.exit_code), ('exited', 0))
        self.assertEqual(result.stdout, payload)

    def test_payload_bounds_and_the_capture_requirement_are_enforced(self):
        cases = (dict(stdin_payload=b'x' * (self.winlaunch.MAX_STDIN_BYTES + 1),
                      capture=self.winlaunch.CaptureLimits()),
                 dict(stdin_payload='text', capture=self.winlaunch.CaptureLimits()),
                 dict(stdin_payload=bytearray(b'x'), capture=self.winlaunch.CaptureLimits()),
                 dict(stdin_payload=b'x'))
        for kwargs in cases:
            with self.subTest(kind=type(kwargs['stdin_payload']).__name__,
                              size=len(kwargs['stdin_payload'])):
                result = self.run_job('pass', **kwargs)
                self.assertEqual((result.status, result.error.stage), ('invalid_input', 'stdin_payload'))

    def test_memory_cap_is_reported_and_enforced_per_process(self):
        allocate = 'import sys\nb = bytearray(128 << 20)\nsys.stdout.write(str(len(b)))\n'
        tight = self.run_job(allocate, capture=self.winlaunch.CaptureLimits(),
                             process_memory_limit_bytes=64 << 20)
        self.assertEqual((tight.status, tight.exit_code), ('exited', 1))
        self.assertEqual(tight.process_memory_limit_bytes, 64 << 20)
        self.assertNotIn(b'134217728', tight.stdout)
        loose = self.run_job(allocate, capture=self.winlaunch.CaptureLimits(),
                             process_memory_limit_bytes=self.winlaunch.DEFAULT_PROCESS_MEMORY_LIMIT_BYTES)
        self.assertEqual((loose.status, loose.exit_code), ('exited', 0))
        self.assertEqual(loose.stdout.strip(), b'134217728')
        self.assertEqual(loose.process_memory_limit_bytes, 256 << 20)
        uncapped = self.run_job(allocate, capture=self.winlaunch.CaptureLimits())
        self.assertEqual(uncapped.exit_code, 0)
        self.assertFalse(hasattr(uncapped, 'process_memory_limit_bytes'))
        for bad in (0, -1, True, 1.0, self.winlaunch.MAX_PROCESS_MEMORY_LIMIT_BYTES + 1):
            with self.subTest(limit=bad):
                rejected = self.run_job('pass', capture=self.winlaunch.CaptureLimits(),
                                        process_memory_limit_bytes=bad)
                self.assertEqual((rejected.status, rejected.error.stage), ('invalid_input', 'memory_limit'))


class ImageIdentity(unittest.TestCase):
    """Controls for the creation-time mapped-image receipt."""

    def setUp(self):
        import gcprofile.winlaunch as winlaunch

        self.winlaunch = winlaunch
        temp = tempfile.TemporaryDirectory(prefix='winlaunch identity 雪 ', dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.python = sys.executable
        self.env = {'SystemRoot': os.environ['SystemRoot']}

    def run_job(self, code, **overrides):
        call = dict(executable=self.python, argv=[self.python, '-I', '-B', '-S', '-c', code],
                    cwd=self.work, env=self.env, timeout=30, capture=self.winlaunch.CaptureLimits())
        return self.winlaunch.run_job(**(call | overrides))

    def test_a_matching_receipt_lets_the_child_run(self):
        identity = self.winlaunch.image_identity(self.python)
        self.assertEqual(len(identity), 3)
        self.assertTrue(all(type(value) is int for value in identity))
        result = self.run_job('print(7)', expected_image_identity=identity)
        self.assertEqual((result.status, result.exit_code, result.stdout.strip()), ('exited', 0, b'7'))
        self.assertEqual(result.cleanup_errors, ())

    def test_a_receipt_for_a_different_file_stops_the_child_before_any_code(self):
        copy = self.work / 'same-bytes.exe'
        shutil.copyfile(self.python, copy)
        expected = self.winlaunch.image_identity(str(copy))
        self.assertNotEqual(expected, self.winlaunch.image_identity(self.python))
        result = self.run_job('open("executed", "wb").write(b"unexpected")', expected_image_identity=expected)
        self.assertEqual(result.status, 'image_mismatch')
        self.assertIsNone(result.exit_code)
        self.assertEqual(result.cleanup_errors, ())
        self.assertFalse((self.work / 'executed').exists())
        self.assertEqual(result.stdout, b'')
        unguarded = self.run_job('open("executed-unguarded", "wb").write(b"expected")')
        self.assertEqual(unguarded.exit_code, 0)
        self.assertTrue((self.work / 'executed-unguarded').exists())

    def test_a_malformed_receipt_is_refused_before_windows(self):
        for value in ((1, 2), (1, 2, 3, 4), (1, 'x', 3), [1, 2, 3], 'identity', None if False else (True, 2, 3)):
            with self.subTest(value=value):
                result = self.run_job('print(1)', expected_image_identity=value)
                self.assertEqual((result.status, result.error.stage), ('invalid_input', 'image_identity'))

    def test_a_child_that_exits_immediately_still_receives_one_creation_event(self):
        identity = self.winlaunch.image_identity(self.python)
        for _ in range(3):
            result = self.run_job('pass', expected_image_identity=identity)
            self.assertEqual((result.status, result.exit_code), ('exited', 0))
            self.assertEqual(result.cleanup_errors, ())


if __name__ == '__main__':
    unittest.main(verbosity=2)
