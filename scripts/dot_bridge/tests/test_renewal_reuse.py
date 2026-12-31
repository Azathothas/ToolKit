# SPDX-License-Identifier: 0BSD
"""A refresh key is good for one renewal. The bridge never sends one twice and never loses the answer.

The token service is a stand-in that rotates the key at each renewal and ends the whole sign-in when a used key comes
again. The official program is a stand-in too, after its public source: it takes auth.lock only for the write, reads the
file again before the request, and finishes a renewal after its input was closed. Every caller is a real process."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import process_watch
import psutil
import pytest
from conftest import make_test_jwt, write_auth_json

from dot_bridge import auth
from dot_bridge.auth import AuthManager, load_auth_file
from dot_bridge.errors import AuthError
from dot_bridge.runtime_env import CodexCandidate

DAYS = 86400
CLIENT = "gateway-token-of-this-test"
SRC = Path(auth.__file__).resolve().parents[1]

PROGRAM = """
import json, os, sys, time, urllib.error, urllib.request
from pathlib import Path
from filelock import FileLock
home, url = Path(os.environ["CODEX_HOME"]), os.environ["TEST_TOKENS"]
def renew(before=0.0):
    doc = json.loads((home / "auth.json").read_text())
    time.sleep(before)
    body = json.dumps({"key": doc["tokens"]["refresh_token"], "who": sys.argv[1]}).encode()
    try:
        new = json.loads(urllib.request.urlopen(urllib.request.Request(url, body), timeout=45).read())
    except urllib.error.HTTPError as exc:
        return "refused" if exc.code == 401 else "down"
    with FileLock(str(home / "auth.lock")):
        doc["tokens"].update(new)
        doc["last_refresh"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        part = home / f"auth.{os.getpid()}.tmp"
        part.write_text(json.dumps(doc))
        os.replace(part, home / "auth.json")
if sys.argv[1] == "the-app":
    time.sleep(max(0, float(sys.argv[2]) - time.time()))
    renew(0.3)
else:
    if os.environ.get("TEST_BY_ITSELF"):
        renew()
    for line in sys.stdin:
        message = json.loads(line)
        if message.get("id") == 1:
            print(json.dumps({"id": 1, "result": {}}), flush=True)
        if message.get("id") == 2:
            said = renew()
            # Measured with the official program: no account after a refusal, an error if the service is down.
            bad = os.environ.get("TEST_BAD_ANSWER") or said == "down"
            account = None if said == "refused" else {"type": "x"}
            print(json.dumps({"id": 2, "error": {"code": 1}} if bad else
                             {"id": 2, "result": {"account": account}}), flush=True)
"""

CALLER = """
import json, sys, time
from pathlib import Path
src, program, home, cfg = sys.argv[1], sys.argv[2], Path(sys.argv[3]), json.loads(sys.argv[4])
sys.path.insert(0, src)
from dot_bridge import auth
from dot_bridge.runtime_env import CodexCandidate
from dot_bridge.upstream import request_deadline
from dot_bridge import renewal
if cfg.get("early_look") is not None:
    auth.EARLY_LOOK_SECONDS = cfg["early_look"]
renewal.ends_with_us = lambda: bool(cfg.get("container"))
renewal.SERVER_SECONDS = cfg.get("server_seconds", renewal.SERVER_SECONDS)
if not cfg.get("own_process"):  # Then nothing here is replaced: another process has to find the program.
    real = auth.run_app_server_rpc
    auth.run_app_server_rpc = lambda argv, **kw: real([sys.executable, program, "app-server"], **kw)
    auth.codex_candidates = lambda *a: [CodexCandidate(name, "path") for name in ("one", "two")]
    renewal.held_by_job = lambda: False
    renewal.official_program_runs = lambda: bool(cfg.get("official"))
if cfg.get("gateway"):
    from dot_bridge.http_server import HttpGatewayConfig, create_http_server, parse_token_specs
    from dot_bridge.mcp_stdio import McpDispatcher
    from dot_bridge.profiles import resolve_profile
    url = cfg["gateway"]
    tools = McpDispatcher(resolve_profile(codex_home=home), base_url=url, asb_url=url + "/asb", tool_set="workers")
    people = parse_token_specs([cfg["client"]])
    server = create_http_server(tools, HttpGatewayConfig(port=0, principals=people))
    print(server.server_address[1], flush=True)
    server.serve_forever()
manager = auth.AuthManager(
    home,
    codex_bin=cfg.get("bin"),
    app_server_timeout=cfg.get("limit", 30),
    desktop_wait_seconds=cfg.get("wait", 0.1),
)
time.sleep(max(0, cfg.get("at", 0) - time.time()))
for _ in range(cfg.get("times", 1)):
    began = time.monotonic()
    try:
        with request_deadline(time.monotonic() + cfg.get("budget", 100)):
            used = auth.load_auth_file(home).access_token
            got = manager.refresh(previous_access_token=used) if cfg.get("refused") else manager.read()
        print("ok", got.refresh_token, flush=True)
        if cfg.get("report_time"):
            print(f"{time.monotonic() - began:.2f}", flush=True)
    except Exception as exc:
        print(getattr(exc, "code", type(exc).__name__), flush=True)
"""


class Tokens(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Answer)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.lock, self.n, self.used, self.reused, self.delay = threading.Lock(), 0, set(), None, 0.0
        self.down = False


class Answer(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        server = self.server
        if "key" not in body:
            return self.say(200, {"models": [], "data": []})
        if server.down:
            return self.say(503, {})
        with server.lock:
            if server.reused or body["key"] in server.used:
                server.reused = server.reused or (body["key"], body["who"])
                return self.say(401, {"error": {"code": "refresh_token_reused"}})
            server.used.add(body["key"])
            server.n += 1
            key = f"rt_{server.n}"
        time.sleep(server.delay)
        now = int(time.time())
        token = make_test_jwt(exp=now + 10 * DAYS, extra_auth={"n": server.n})
        self.say(200, {"access_token": token, "id_token": token, "refresh_token": key})

    def do_GET(self):
        self.say(200, {"models": [], "data": []})

    def say(self, status, body):
        data = json.dumps(body).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass  # The program was ended. The new key is lost.

    def log_message(self, *args):
        pass


class Case:
    def __init__(self, root, tokens):
        self.root, self.tokens, self.home, self.running, self.way = root, tokens, root / "home", [], {}
        (root / "program.py").write_text(PROGRAM)
        (root / "caller.py").write_text(CALLER)
        self.env = {**os.environ, "TEST_TOKENS": tokens.url, "CODEX_HOME": str(self.home)}
        self.env["CG_PROFILES_CONFIG"] = str(root / "none.json")
        if os.name == "nt":
            self.env["LOCALAPPDATA"] = str(root / "local")
        # Should a real program ever start here, it reaches only this service, and no proxy lets it out.
        self.env["CODEX_REFRESH_TOKEN_URL_OVERRIDE"] = tokens.url
        for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
            self.env[name] = "http://127.0.0.1:9"
        self.env["NO_PROXY"] = "127.0.0.1"
        self.bin = root / ("codex.cmd" if os.name == "nt" else "codex")
        shell = '@"{}" "{}" %*\n' if os.name == "nt" else '#!/bin/sh\nexec "{}" "{}" "$@"\n'
        self.bin.write_text(shell.format(sys.executable, root / "program.py"))
        self.bin.chmod(0o700)

    def key(self, left):
        """A key that was issued days ago and has `left` seconds to go."""
        write_auth_json(self.home, exp=int(time.time()) + left, refresh_token="rt_0")
        path = self.home / "auth.json"
        doc = json.loads(path.read_text())
        now = time.time()
        doc["tokens"]["access_token"] = aged(now - 9 * DAYS, now + left)
        doc["last_refresh"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 9 * DAYS))
        path.write_text(json.dumps(doc))
        return self

    def start(self, script, *args, **env):
        child = subprocess.Popen(
            [sys.executable, str(self.root / script), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env={**self.env, **env},
            **({} if os.name == "nt" else {"start_new_session": True}),
            **self.way,
        )
        self.running.append(child)
        return child

    def caller(self, **cfg):
        extra = cfg.pop("env", {})
        return self.start(
            "caller.py", str(SRC), str(self.root / "program.py"), str(self.home), json.dumps(cfg), **extra
        )

    def app(self, at):
        """The official app. It acts at a given time."""
        return self.start("program.py", "the-app", str(at))

    def stored(self):
        return load_auth_file(self.home).refresh_token

    def used_once(self, renewals):
        assert self.tokens.reused is None, self.tokens.reused
        assert self.tokens.n == renewals and self.stored() == f"rt_{renewals}"


def aged(iat, exp):
    import base64

    head, body, end = make_test_jwt(exp=int(exp)).split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    claims["iat"] = int(iat)
    return ".".join((head, base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode(), end))


class closing_job:
    """A Windows job that no program can leave and that ends all of them when it closes."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        class Limits(ctypes.Structure):
            _fields_ = [
                ("times", ctypes.c_int64 * 2),
                ("flags", wintypes.DWORD),
                ("sizes", ctypes.c_size_t * 2),
                ("processes", wintypes.DWORD),
                ("affinity", ctypes.c_size_t),
                ("classes", wintypes.DWORD * 2),
                ("counters", ctypes.c_uint64 * 6),
                ("memory", ctypes.c_size_t * 4),
            ]

        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateJobObjectW.restype = ctypes.c_void_p
        self.handle = ctypes.c_void_p(self.kernel.CreateJobObjectW(None, None))
        limits = Limits(flags=0x2000)
        done = self.kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits))
        assert done, ctypes.get_last_error()

    def take(self, suspended):
        import ctypes

        process = ctypes.c_void_p(int(suspended._handle))
        assert self.kernel.AssignProcessToJobObject(self.handle, process), ctypes.get_last_error()
        ctypes.WinDLL("ntdll").NtResumeProcess(process)

    def close(self):
        self.kernel.CloseHandle(self.handle)


def words(*children):
    return [child.communicate(timeout=60)[0].split("\n")[:-1] for child in children]


def settle(case, renewals, seconds=25):
    """An early renewal runs beside everything. Wait for its key."""
    end = time.monotonic() + seconds
    while time.monotonic() < end and not (case.tokens.n >= renewals and case.stored() == f"rt_{renewals}"):
        time.sleep(0.1)
    time.sleep(1)


@pytest.fixture
def case(tmp_path):
    tokens = Tokens()
    threading.Thread(target=tokens.serve_forever, daemon=True).start()
    this = Case(tmp_path, tokens)
    yield this
    for child in this.running:
        if child.poll() is None:
            child.kill()
    tokens.shutdown()
    tokens.server_close()


def test_a_slow_answer_is_waited_for_and_no_second_program_asks(case):
    case.key(-10).tokens.delay = 12.0
    assert words(case.caller(limit=5)) == [["ok rt_1"]]
    case.used_once(1)


def test_the_budget_of_a_caller_ends_its_wait_and_not_the_renewal(case):
    case.key(-10).tokens.delay = 14.0
    first = case.caller(budget=1.5)
    started = time.monotonic()
    assert first.stdout.readline().strip() != "ok rt_1" and time.monotonic() - started < 13
    # The next process waits for the open renewal and takes its result.
    assert words(case.caller()) == [["ok rt_1"]]
    case.used_once(1)


def test_the_end_of_the_whole_process_tree_does_not_lose_the_new_key(case):
    case.key(-10).tokens.delay = 3.0
    first = case.caller()
    end = time.monotonic() + 30
    while not case.tokens.n and time.monotonic() < end:
        time.sleep(0.05)
    assert case.tokens.n == 1
    # What an app does when it closes a tool: every descendant that it can find.
    family = {first.pid: psutil.Process(first.pid)}
    process_watch.descendants(family)  # Not psutil's own list: that one can hold a program of somebody else.
    for process in family.values():
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass
    if os.name != "nt":
        try:
            os.killpg(first.pid, 9)
        except ProcessLookupError:
            pass
    assert words(case.caller()) == [["ok rt_1"]]
    case.used_once(1)


def test_a_renewal_without_a_caller_is_in_the_report(case):
    case.key(-10).tokens.delay = 2.0
    first = case.caller()
    while not case.tokens.n and first.poll() is None:
        time.sleep(0.05)
    first.kill()
    first.wait(10)
    settle(case, 1)
    report = auth.load_refresh_report(case.home)
    assert (report["status"], report["strategy"], report["caller_ended"]) == ("ok", "app_server", True)
    # A later renewal of another kind has its own report.
    AuthManager(case.home)._report("failed", None, None, [])
    assert "caller_ended" not in auth.load_refresh_report(case.home)


def test_a_program_that_stores_the_key_and_answers_with_an_error_is_not_asked_again(case):
    assert words(case.key(-10).caller(env={"TEST_BAD_ANSWER": "1"})) == [["ok rt_1"]]
    case.used_once(1)


def test_eight_processes_at_once_renew_once(case):
    case.key(-10).tokens.delay = 0.5
    assert words(*[case.caller(times=2) for _ in range(8)]) == [["ok rt_1"] * 2] * 8
    case.used_once(1)


def test_two_gateways_of_one_home_renew_once(case):
    case.key(-10).tokens.delay = 0.5
    gateways = [case.caller(gateway=case.tokens.url, client=CLIENT) for _ in range(2)]
    ports = [int(g.stdout.readline()) for g in gateways]
    status = []

    def ask(port):
        head = {"Authorization": f"Bearer {CLIENT}"}
        request = urllib.request.Request(f"http://127.0.0.1:{port}/v1/models", headers=head)
        try:
            status.append(urllib.request.urlopen(request, timeout=60).status)
        except urllib.error.HTTPError as exc:
            status.append(exc.code)

    threads = [threading.Thread(target=ask, args=(port,)) for port in ports * 3]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert len(status) == 6 and 401 not in status
    case.used_once(1)


# --- the rules, without processes --------------------------------------------------------------------------------


def one_that_hangs(case, monkeypatch, started):
    """Two programs. The first answers `initialize` and then nothing."""
    hang = "import json, time; input(); print(json.dumps({'id': 1, 'result': {}}), flush=True); time.sleep(600)"
    real = auth.run_app_server_rpc
    program = [sys.executable, str(case.root / "program.py"), "app-server"]
    monkeypatch.setenv("TEST_TOKENS", case.tokens.url)
    monkeypatch.setattr(auth, "RENEWAL_ANSWER_SECONDS", 2.0)
    monkeypatch.setattr(auth, "codex_candidates", lambda *a: [CodexCandidate(n, "from " + n) for n in ("one", "two")])

    def run(argv, *, opened, **kw):
        def note(pid, in_job):
            started.append((argv[0], pid))
            opened(pid, in_job)

        if argv[0] == "two":
            return real(program, opened=note, **{**kw, "timeout": 20})
        return real([sys.executable, "-c", hang], opened=note, **{**kw, "timeout": 5})

    monkeypatch.setattr(auth, "run_app_server_rpc", run)


def test_a_program_that_never_answers_ends_after_its_time(case, monkeypatch):
    """With a key that has run out nothing is left to lose, so the next program is asked."""
    started = []
    one_that_hangs(case.key(-10), monkeypatch, started)
    assert AuthManager(case.home, desktop_wait_seconds=0).read().refresh_token == "rt_1"
    assert [name for name, _ in started] == ["one", "two"]
    # In a container whose first process collects no children an ended program keeps its PID as a zombie.
    assert auth._born(started[0][1]) is None
    case.used_once(1)


def test_a_key_that_still_counts_goes_to_one_program_only_and_the_silent_one_is_last_the_next_time(case, monkeypatch):
    started = []
    one_that_hangs(case.key(5 * DAYS), monkeypatch, started)
    used = load_auth_file(case.home).access_token
    with pytest.raises(AuthError, match="refresh_timeout"):
        AuthManager(case.home, desktop_wait_seconds=0).refresh(previous_access_token=used)
    assert [name for name, _ in started] == ["one"]
    # A program that always hangs must not keep the user signed out until the key has run out.
    monkeypatch.setattr(auth, "_EXPIRED_FAILURES", {})  # The same failure answers for 20 s.
    AuthManager(case.home, desktop_wait_seconds=0).refresh(previous_access_token=used)
    assert [name for name, _ in started] == ["one", "two"]
    case.used_once(1)


def test_a_program_that_another_process_left_ends_after_its_time(case, monkeypatch):
    case.key(-10)
    left = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    case.running.append(left)
    manager = AuthManager(case.home)
    elapsed = 0.0

    def advance(seconds):
        nonlocal elapsed
        assert elapsed < 1 and left.poll() is None
        elapsed += seconds

    clock = SimpleNamespace(time=time.time, monotonic=lambda: elapsed, sleep=advance)
    monkeypatch.setattr(auth, "time", clock)
    monkeypatch.setattr(auth, "RENEWAL_LIMIT_SECONDS", 1.0)
    manager._note_renewal(left.pid)
    assert manager._wait_for_open_renewal(None)
    assert 1 <= elapsed < 1.2
    left.wait(5)


def test_the_end_of_a_command_does_not_wait_for_the_program(case):
    case.key(-10).tokens.delay = 8.0
    started = time.monotonic()
    child = case.caller(budget=1.5)
    assert words(child) == [["backend_error"]] and child.returncode == 0
    assert time.monotonic() - started < 7
    assert words(case.caller()) == [["ok rt_1"]]
    case.used_once(1)


def test_a_clock_that_is_set_does_not_end_a_program(case, monkeypatch):
    case.key(-10).tokens.delay = 4.0
    first = case.caller()
    while not case.tokens.n and first.poll() is None:
        time.sleep(0.05)
    first.kill()
    record = AuthManager(case.home)._open_renewal()
    assert auth._born(record["pid"]) == record["born"]
    monkeypatch.setattr(auth.time, "time", lambda: 1.0)
    assert AuthManager(case.home)._wait_for_open_renewal(None)
    case.used_once(1)


def test_words_of_the_system_around_the_pid_do_no_harm(case, monkeypatch):
    noise = "import sys; sys.stderr.write('\\nld.so: ignored.\\n')\n"
    monkeypatch.setattr(auth, "_DETACH", noise + auth._DETACH + noise)
    proc, pid, _ = auth._start_app_server([sys.executable, "-c", "input()"], dict(os.environ))
    assert pid != proc.pid and auth._born(pid)
    proc.stdin.close()


def test_without_the_help_of_a_second_python_the_program_starts_itself(case, monkeypatch):
    program = [sys.executable, "-c", "print(1)"]
    monkeypatch.setattr(sys, "executable", str(case.root / "gone"))
    proc, pid, _ = auth._start_app_server(program, dict(os.environ))
    assert proc.pid == pid and proc.stdout.read().strip() == b"1"


@pytest.mark.parametrize("starter", ["pass", "import time; time.sleep(600)"])
def test_a_starter_without_an_answer_is_no_reason_for_a_second_start(starter, monkeypatch):
    """Perhaps it started the program. It also has a time limit, because its caller holds the lock."""
    monkeypatch.setattr(auth, "_DETACH", starter)
    monkeypatch.setattr(auth, "STARTER_SECONDS", 3.0)
    began = time.monotonic()
    with pytest.raises(OSError, match="no answer"):
        auth._start_app_server([sys.executable, "-c", "print(1)"], dict(os.environ))
    assert time.monotonic() - began < 15


def test_little_time_is_left_and_the_program_still_gets_its_own(case, monkeypatch):
    """With a key that has run out the real program renews before it answers the first request."""
    case.key(-10).tokens.delay = 9.0
    real = auth.run_app_server_rpc
    program = [sys.executable, str(case.root / "program.py"), "app-server"]
    monkeypatch.setenv("TEST_TOKENS", case.tokens.url)
    monkeypatch.setenv("TEST_BY_ITSELF", "1")
    monkeypatch.setattr(auth, "LADDER_SECONDS", 1.5)
    monkeypatch.setattr(auth, "codex_candidates", lambda *a: [CodexCandidate("one", "path")])
    monkeypatch.setattr(auth, "run_app_server_rpc", lambda argv, **kw: real(program, **kw))
    assert AuthManager(case.home, desktop_wait_seconds=0).read().refresh_token == "rt_2"
    case.used_once(2)


@pytest.mark.skipif(os.name != "nt", reason="Only Windows has jobs.")
def test_a_job_that_holds_the_program_is_in_the_report(case):
    import ctypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = ctypes.c_void_p
    kernel.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    job = kernel.CreateJobObjectW(None, None)
    case.way = {"creationflags": 0x4}  # Suspended, so that the job has it before it starts anything.
    child = case.key(-10).caller()
    assert kernel.AssignProcessToJobObject(job, int(child._handle)), ctypes.get_last_error()
    ctypes.WinDLL("ntdll").NtResumeProcess(ctypes.c_void_p(int(child._handle)))
    assert words(child) == [["ok rt_1"]]
    kernel.CloseHandle(ctypes.c_void_p(job))
    report = json.loads((case.home / ".dot_bridge" / auth.REFRESH_REPORT_NAME).read_text())
    assert report["attempts"][0]["in_job"] is True


@pytest.mark.parametrize(("number", "asked"), [(errno.EACCES, 1), (errno.ENOSPC, 0)])
def test_only_a_full_disk_stops_a_renewal(case, monkeypatch, number, asked):
    case.key(-10)
    real, write = auth.run_app_server_rpc, auth.atomic_write_text

    def refuse(path, *args, **kw):
        if path.name == auth.OPEN_RENEWAL_NAME:
            raise OSError(number, "no")
        return write(path, *args, **kw)

    program = [sys.executable, str(case.root / "program.py"), "app-server"]
    monkeypatch.setenv("TEST_TOKENS", case.tokens.url)
    monkeypatch.setattr(auth, "atomic_write_text", refuse)
    monkeypatch.setattr(auth, "codex_candidates", lambda *a: [CodexCandidate("one", "path")])
    monkeypatch.setattr(auth, "run_app_server_rpc", lambda argv, **kw: real(program, **kw))
    try:
        AuthManager(case.home, desktop_wait_seconds=0).read()
    except AuthError as exc:
        assert number == errno.ENOSPC and "disk is full" in str(exc)
    assert case.tokens.n == asked


@pytest.mark.parametrize("text", ["", "[1]", '{"pid": -5, "born": 1.0, "asked": 1.0}', '{"pid": 1', '{"pid": "x"}'])
def test_a_damaged_record_blocks_nobody(case, text):
    (case.home / ".dot_bridge").mkdir(parents=True)
    (case.home / ".dot_bridge" / auth.OPEN_RENEWAL_NAME).write_text(text)
    assert AuthManager(case.home)._wait_for_open_renewal(None)
